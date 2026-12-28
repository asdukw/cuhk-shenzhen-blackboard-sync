"""把课程 Due / To Do 数据渲染为按优先级排列的 ``due.md``。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from bb_sync.blackboard.models import (
    BASE,
    PAST_EVENT_RETENTION_DAYS,
    Course,
    DeadlineEvidence,
    DueFileStatus,
    DueItem,
    EventChange,
)
from bb_sync.core.deadline_time import (
    SOURCE_NAMES,
    dates_for,
    extract_time,
    extract_times,
    has_unparsed_clock,
    resolve_deadline,
)
from bb_sync.core.errors import BbSyncError
from bb_sync.core.project import project_stage
from bb_sync.core.submission import RESULT_RELEASE

#: 分组顺序就是学生处理任务的优先级；「已过期事件」只是留档回看，所以排最后。
_BUCKET_ORDER = (
    "conflict",
    "overdue",
    "window",
    "today",
    "tomorrow",
    "next_7_days",
    "future",
    "unknown",
    "past_content",
    "past_events",
)
_BUCKET_LABELS = {
    "conflict": "截止时间冲突，请优先核对",
    "overdue": "已逾期",
    "window": "交付区间内",
    "past_content": "日期已过，提交状态待核实",
    "today": "今天",
    "tomorrow": "明天",
    "next_7_days": "未来 7 天",
    "future": "之后",
    "unknown": "日期未知",
    "past_events": "已过期事件",
}

#: 非普通任务的待办类型标签；顺序即汇总文案里的出现顺序。
#: ``assignment`` 包括公告与内容区提取的作业，和 To Do 模块的普通任务区分开。
_KIND_LABELS = {"quiz": "测验", "exam": "考试", "assignment": "作业"}

#: 一次性事件：测验 / 考试日期过了只能回看。作业不同——逾期可能只是还没交，
#: 仍然要留在「已逾期」里提醒。
_EVENT_KINDS = frozenset({"quiz", "exam"})


def kind_label(kind: str) -> str:
    """返回待办类型的中文标签；普通任务返回空串。"""
    return _KIND_LABELS.get(kind, "")


def _is_past_event(item: DueItem, today: date) -> bool:
    """公告里的一次性事件（测验 / 考试）日期已过：它只能回看，没法再「做」。

    与 ``overdue`` 的区别：To Do 模块的逾期任务意味着「还没交」，仍然要行动；
    考完的测验 / 考试已是历史，混进待办里只会淹没真正要做的事。
    """
    return item.kind in _EVENT_KINDS and item.due_date is not None and item.due_date < today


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
        if item.kind in _EVENT_KINDS or any(
            s in item.sources for s in ("grades", "content", "announcement")
        ):
            return f"已过 {-delta} 天"
        return f"逾期 {-delta} 天"
    if delta == 0:
        return "今天"
    if delta == 1:
        return "明天"
    return f"还有 {delta} 天"


def _escape_markdown(text: str) -> str:
    """转义会改变 Markdown 结构的常见字符，同时保留可读标题。"""
    text = re.sub(r"\s+", " ", text).strip().replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_\[\]])", r"\\\1", text)


def _sort_key(item: DueItem) -> tuple[date, str, str]:
    return (_first_date(item) or date.max, item.course_label, item.title)


def sort_due_items(items: list[DueItem]) -> list[DueItem]:
    """按截止日期、课程和任务名返回稳定排序的新列表。"""
    return sorted(items, key=_sort_key)


# 只接受整行都是一种作业名称和一个编号的写法。编号之间的符号、空格不能删除。
_HOMEWORK_TITLE = re.compile(r"(homework(?: assignment)?|hw|assignment) *(?:[#:-] *)?0*([0-9]+)")


def _task_title(title: str) -> str:
    """各来源和勾选迁移共用同一规则。保留文字、分词边界、编号范围和 C++ 等符号。"""
    title = " ".join(title.split()).lower()
    if match := _HOMEWORK_TITLE.fullmatch(title):
        return f"hw{match[2]}"
    scope, sep, deliverable = title.partition(" · ")
    if stage := project_stage(scope, full=True):
        return stage.lower() + sep + deliverable
    return title


def _former_notice_titles(item: DueItem) -> set[str]:
    """只用于比对旧清单，不参与当前任务的去重和勾选转移。"""
    title = _task_title(_escape_markdown(item.title))
    # 旧版将中文编号作业当成未命名提交。只在原句明确出现该编号时允许升级。
    if title.startswith("作业"):
        return {
            _task_title(_escape_markdown("未命名提交 · " + e.text))
            for e in item.deadline_evidence
            if e.source == "announcement" and title in e.text
        }
    scope, sep, deliverable = title.partition(" · ")
    if "project" not in scope:
        return set()
    older = {scope} if sep else set()
    if project_stage(scope, full=True):
        project = scope.partition(" - part ")[0]
        if sep:
            older.add(project + sep + deliverable)
        if re.fullmatch(r"project\s*#?\s*\d+", project):
            older.add(project)
    return older


def _legacy_label(item: DueItem) -> str:
    """仅旧式无来源、无证据的记录兼容两种编号体系，真实扫描不能按同日绑定。"""
    if item.sources or item.deadline_evidence or item.content_id or item.evidence or item.due_text:
        return ""
    match = _HOMEWORK_TITLE.fullmatch(" ".join(item.title.split()).lower())
    return match[1] if match else ""


def _same_event(left: DueItem, right: DueItem) -> bool:
    """仅在同课程内比较。作业阶段、考试与作业不能仅因日期相同而合并。"""
    if not left.course_id or left.course_id != right.course_id:
        return False
    if left.kind in _EVENT_KINDS or right.kind in _EVENT_KINDS:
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
    title = _task_title(left.title)
    return bool(title) and title == _task_title(right.title)


def _join(primary: DueItem, extra: DueItem, *, content: bool = False) -> DueItem:
    """先保存两条原始依据，再选择展示名称和日期。课程内容入口提供稳定标识。"""
    title = extra.title if content and "todo" not in primary.sources else primary.title
    aliases = primary.aliases
    reasons = (*primary.review_reasons, *extra.review_reasons)
    if not content and _task_title(primary.title) != _task_title(extra.title):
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

    titles = Counter((c.course_id, _task_title(c.title)) for c in content)
    for entry in content:
        title = _task_title(entry.title)
        candidates = []
        for index, item in enumerate(merged):
            if item.course_id != entry.course_id or item.kind in _EVENT_KINDS:
                continue
            if item.content_id:
                if item.content_id == entry.content_id:
                    candidates = [index]
                    break
            elif title and title == _task_title(item.title):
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
    return item.course_id, _task_title(item.title)


def merge_due_items(
    todo_items: list[DueItem],
    announcement_items: list[DueItem],
    content_items: Collection[DueItem] = (),
) -> list[DueItem]:
    """汇总三类任务。同一作业在多份公告中改期时保留每份日期证据。"""
    merged = [
        replace(x, sources=("todo",)) if content_items and not x.sources else x for x in todo_items
    ]
    notices: list[DueItem] = []
    seen: dict[tuple[str, str], int] = {}
    for raw in announcement_items:
        notice = (
            replace(raw, sources=("announcement",)) if content_items and not raw.sources else raw
        )
        # 多批公告可能重复包含同一条记录。标题不同的考试即使同日也分别保留。
        if notice.kind in _EVENT_KINDS and notice in notices:
            continue
        key = _notice_key(notice)
        if notice.kind == "assignment" and key[1] and notice.deadline_evidence:
            if key in seen:
                index = seen[key]
                notices[index] = _join(notices[index], notice)
                continue
            seen[key] = len(notices)
        notices.append(notice)

    unmatched = []
    for notice in notices:
        indices = [i for i, t in enumerate(merged) if _same_event(notice, t)]
        # 早期无来源的作业容器和公告有两套编号。只兼容当日一对一的旧数据。
        if (
            not indices
            and notice.kind == "assignment"
            and notice.course_id
            and notice.due_date
            and _legacy_label(notice) == "homework assignment"
        ):
            day = (notice.course_id, notice.due_date)
            same_notices = [
                a for a in notices if (a.course_id, a.due_date) == day and a.kind == "assignment"
            ]
            same_tasks = [
                i
                for i, t in enumerate(merged)
                if (t.course_id, t.due_date) == day and t.kind == "task"
            ]
            if (
                len(same_notices) == len(same_tasks) == 1
                and _legacy_label(merged[same_tasks[0]]) == "assignment"
            ):
                indices = same_tasks
        if len(indices) == 1:
            i = indices[0]
            merged[i] = _join(merged[i], notice)
        else:
            unmatched.append(notice)
    merged.extend(unmatched)
    return _merge_content(merged, content_items) if content_items else merged


def merge_grade_deadlines(
    course: Course,
    items: list[DueItem],
    rows: list[tuple[str, DeadlineEvidence]],
) -> list[DueItem]:
    """只在本课程内按唯一名称补日期。遇到重名保留候选，禁止按行序号猜测。"""
    merged = list(items)

    def key(title: str) -> str:
        if course.code:
            title = re.sub(
                rf"^{re.escape(course.code)}(?:\s*[:：_-]\s*|\s+)", "", title.strip(), flags=re.I
            )
        return _task_title(title)

    counts = Counter(key(title) for title, _ in rows)
    for title, record in rows:
        label = key(title)
        matches = [
            i
            for i, t in enumerate(items)
            if t.course_id == course.bb_id and label and key(t.title) == label
        ]
        indices = [i for i in matches if items[i].kind not in _EVENT_KINDS]
        notes = []
        for i in matches:
            event = merged[i]
            if event.kind not in _EVENT_KINDS or not event.due_date or event.due_date == record.day:
                continue
            note = (
                f"同名{kind_label(event.kind)}举行日 {event.due_date}，"
                f"My Grades 截止日 {record.day or '未知'}，请分别核对"
            )
            notes.append(note)
            merged[i] = replace(
                event, review_reasons=tuple(dict.fromkeys((*event.review_reasons, note)))
            )
        if len(indices) == 1 and counts[label] == 1:
            i = indices[0]
            task = items[i]
            merged[i] = resolve_deadline(
                replace(task, review_reasons=tuple(dict.fromkeys((*task.review_reasons, *notes)))),
                record,
            )
            continue
        reason = (
            "My Grades 存在同名候选，请核对归属"
            if indices or counts[label] > 1
            else "仅在 My Grades 找到，请核对作业入口"
        )
        merged.append(
            resolve_deadline(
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


def display_title(item: DueItem) -> str:
    """待办在人读输出里的标题：有来源分歧时附上公告里的另一种叫法。

    ``due.md`` 与终端的待办明细共用这一个函数，两处措辞不会走偏。
    """
    if not item.aliases:
        return item.title
    return f"{item.title}（公告称 {'、'.join(item.aliases)}）"


#: due.md 里复选框行的形状：``- [ ] …`` / ``- [x] …``。
_CHECKBOX_LINE_RE = re.compile(r"^- \[(?P<mark>[ xX])\] (?P<body>.*)$")

# 时间说明可能直接引用含括号的原句。生成时正文里的方括号已转义，以课程链接为界。
_RELATIVE_TIME_RE = re.compile(r"(?<=\*\*)（.*?）(?= — \[)")

#: 来源分歧注记（如「（公告称 Homework assignment 4）」）；只是展示信息，
#: 不参与勾选签名，否则公告措辞一变，已勾选的条目就会复位。
_ALIAS_NOTE_RE = re.compile(r"（公告称 [^）]*）")

#: 生成区边界。同步只替换这两个标记之间的内容，标记之外的笔记和手动待办原样保留。
_BLOCK_BEGIN = "<!-- bb-sync:begin -->"
_BLOCK_END = "<!-- bb-sync:end -->"
_MANUAL_NOTE = "<!-- 以下为手动维护内容，bb-sync 同步时不会覆盖 -->"


# Content 的条目 ID 独立于标题和截止日期，老师改期或重命名不会重置勾选。
_CONTENT_MARK = re.compile(r"<!-- bb-sync:item ([A-Za-z0-9_]+) ([A-Za-z0-9_]+) -->$")


@dataclass
class PendingContent:
    """只保存旧清单里可直接核实的正文结构，不复制原文，不冻结老师对措辞和日期的修改。"""

    window: bool = False
    timing: bool = False
    steps: int = 0
    rules: int = 0
    day: date | None = None
    content_dated: bool = False
    timed_day: date | None = None
    conflict: bool = False
    conflict_sources: set[str] = field(default_factory=set)

    def record_timing(self, text: str) -> None:
        """正文时间有时只出现在交付步骤中，复用解析器确认其来源，不把评分日期归给正文。"""
        if not self.day:
            return
        from bb_sync.core.content_tasks import saved_content_deadlines

        records = saved_content_deadlines(text, self.day)
        self.content_dated |= any(e.day for e in records)
        if any(e.day == self.day and e.time for e in records):
            self.timed_day = self.day

    def reduced(self, item: DueItem, *, merged: bool = False) -> bool:
        # 合并前只能核对正文自身的日期。来自其他来源的日期在写入前一起核对。
        if self.content_dated and not item.due_window:
            dates = [e for e in dates_for(item) if e.day and e.source == "content"]
            if not dates:
                return True
            # 同日从明确时刻退化到仅日期时复查。老师真的改期时不能沿用原时刻。
            if self.timed_day and all(e.day == self.timed_day and not e.time for e in dates):
                return True
        # 来源消失不能作为冲突解除的依据。允许各方修订到同一日期。
        if (
            merged
            and self.conflict
            and not item.date_conflict
            and self.conflict_sources - {e.source for e in dates_for(item) if e.day}
        ):
            return True
        if merged and self.day and not (item.due_date or item.due_window or item.date_conflict):
            return True
        return (
            (self.window and not item.due_window)
            or (self.timing and not item.content_due_text)
            or self.steps > len(item.deliverables)
            or self.rules > len(item.requirements)
        )


def _pending_content(markdown: str) -> dict[str, dict[str, PendingContent]]:
    """只读生成区内未勾选的主任务，已勾选的子步骤仍计入原有步骤数。"""
    _, begin, tail = markdown.partition(_BLOCK_BEGIN)
    managed, end, _ = tail.partition(_BLOCK_END)
    pending: dict[str, dict[str, PendingContent]] = {}
    if not begin or not end:
        return pending
    active = None
    for line in managed.splitlines():
        if not line.startswith("  "):
            active = None
            if line.startswith("- [ ] ") and (match := _CONTENT_MARK.search(line.rstrip())):
                active = PendingContent(
                    conflict="截止时间冲突，日期仅供排序" in line,
                    window=bool(
                        re.match(r"- \[ \] \*\*\d{4}-\d\d-\d\d 至 \d{4}-\d\d-\d\d\*\*", line)
                    ),
                )
                if day := re.match(r"- \[ \] \*\*(\d{4}-\d\d-\d\d)\*\*", line):
                    try:
                        active.day = date.fromisoformat(day[1])
                    except ValueError:
                        active.day = None
                pending.setdefault(match[1], {})[match[2]] = active
        elif active is not None:
            if active.conflict:
                for key, label in SOURCE_NAMES.items():
                    if line.startswith(f"  - {label} · "):
                        active.conflict_sources.add(key)
            if line.startswith("  - Content 交付区间 · "):
                active.window = True
            elif line.startswith("  - 时间原文 · "):
                active.timing = True
                # 独立原文优先于单个步骤。多日期和区间并存时，某一步的日期不能代表整项。
                active.content_dated = False
                active.timed_day = None
                active.record_timing(line.removeprefix("  - 时间原文 · "))
            elif line.startswith(("  - [ ] ", "  - [x] ", "  - [X] ")):
                active.steps += 1
                active.record_timing(line[len("  - [ ] ") :])
            elif line.startswith("    - "):
                active.rules += 1
    return pending


def _read_previous(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        raise BbSyncError(f"无法读取原待办，未写入 {path}（{exc}）") from exc


def pending_content_details(path: Path) -> dict[str, dict[str, PendingContent]]:
    return _pending_content(_read_previous(path))


def pending_content_by_course(path: Path) -> dict[str, set[str]]:
    return {course: set(items) for course, items in pending_content_details(path).items()}


def _content_marker(item: DueItem) -> str:
    marker = f"<!-- bb-sync:item {item.course_id} {item.content_id} -->"
    return marker if _CONTENT_MARK.fullmatch(marker) else ""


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
        text = _escape_markdown(step)
        box = "[x]" if marker and f"{marker} {text}" in done else "[ ]"
        lines.append(f"  - {box} {text}")
    lines.append(f"  - 来源 · {sources} · 提交状态未核实")
    if item.content_due_text and item.content_due_text not in item.deliverables:
        lines.append("  - 时间原文 · " + _escape_markdown(item.content_due_text))
    elif (
        item.due_date and not item.content_due_text and item.due_text and not item.deadline_evidence
    ):
        origin = "To Do" if "todo" in item.sources else "公告"
        lines.append(f"  - 日期来自{origin} · " + _escape_markdown(item.due_text))
    if item.due_date and item.due_window:
        lines.append(f"  - Content 交付区间 · {item.due_window[0]} 至 {item.due_window[1]}")
    if item.requirements:
        lines.append("  - 要求")
        lines.extend(f"    - {_escape_markdown(rule)}" for rule in item.requirements)

    return lines


def _item_signature(item: DueItem) -> str:
    """条目的稳定签名：日期 + 课程 + 标题，不含随日期变化的相对时间。

    用户在 due.md 里勾选后，下次运行靠它认回同一条待办并保留 ``[x]``。
    """
    due = item.due_date.isoformat() if item.due_date else "日期未知"
    course_url = f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={item.course_id}"
    label = kind_label(item.kind)
    badge = f"【{label}】" if label else ""
    return (
        f"**{due}** — [{_escape_markdown(item.course_label)}]({course_url}) — "
        f"{badge}{_escape_markdown(item.title)}"
    )


# 旧文件没有内容 ID 的任务也有课程链接。不能丢掉学期信息后再用课程代码猜。
_COURSE_CODE_RE = re.compile(r"\b[A-Z]{3,4}\d{4}[A-Z]?\b")
_COURSE_ROW = re.compile(
    r"^\*\*(?P<day>[^*]+)\*\* — \[(?P<course>.*?)\]\("
    + re.escape(BASE)
    + r"/webapps/blackboard/execute/launcher\?type=Course&id=(?P<id>[A-Za-z0-9_]+)\) — "
    r"(?P<badge>【(?:作业|测验|考试)】)?(?P<title>.+)$"
)
# 同课的同名事件可能有多场。保留重数，允许改期，但不能用同日的其他任务顶替。
NoticeKeys = Counter[tuple[str, str]]
_NOTICE_KINDS = {f"【{label}】": kind for kind, label in _KIND_LABELS.items()}


@dataclass(frozen=True)
class _PendingNotice:
    kind: str
    title: str
    excerpts: frozenset[str]
    day: date | None = None
    checked: bool = False
    timed: bool = False
    result_excerpt: str = ""


def _notice_title(kind: str, title: str) -> str:
    """测验与考试须按完整标题比对，不能套用作业编号或项目阶段别名。"""
    return title.strip().casefold() if kind in _EVENT_KINDS else _task_title(title)


def _missing_events(
    prior: list[_PendingNotice], active: Counter[date | None], changes: set[EventChange]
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


def observed_notices(items: Collection[DueItem]) -> list[_PendingNotice]:
    """将同轮首读的公告任务按旧清单的规则核对，不依赖磁盘上已有该记录。"""
    return [
        _PendingNotice(
            item.kind,
            _notice_title(item.kind, _escape_markdown(item.title)),
            frozenset(),
            item.due_date,
            timed=bool(item.due_time),
        )
        for item in items
    ]


def _lost_notice_times(
    course_id: str, expected: list[_PendingNotice], items: Collection[DueItem]
) -> set[str]:
    """同一作业同日失去公告时刻须复查，不能借另一来源的时刻掩盖。改期可不再给出钟点。"""
    timed = {
        (r.title, r.day) for r in expected if r.timed and not r.checked and r.kind == "assignment"
    }
    if not timed:
        return set()
    lost = set()
    for item in items:
        if item.course_id != course_id or item.kind in _EVENT_KINDS:
            continue
        title = _notice_title("assignment", _escape_markdown(item.title))
        days = [e for e in dates_for(item) if e.source == "announcement" and e.day]
        if days and all((title, e.day) in timed and not e.time for e in days):
            # 仅当原公告逐字未变且唯一时刻确为成绩发布时间，才纠正旧版误记。
            if (
                len(days) == 1
                and not days[0].clock_unparsed
                and all(
                    r.result_excerpt and r.result_excerpt == _escape_markdown(days[0].display_text)
                    for r in expected
                    if r.timed and r.title == title and r.day == days[0].day
                )
            ):
                continue
            lost.add(title)
    return lost


def missing_announcements(
    course_id: str,
    expected: list[_PendingNotice],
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
        if kind not in _EVENT_KINDS:
            continue
        prior = [r for r in expected if (r.kind, r.title) == key]
        active = Counter(
            t.due_date
            for t in items
            if t.course_id == course_id
            and t.kind == kind
            and ("announcement" in t.sources or not t.sources)
            and _notice_title(kind, _escape_markdown(t.title)) == title
        )
        revisions = {
            c
            for c in changes
            if c.kind == kind and _notice_title(kind, _escape_markdown(c.title)) == title
        }
        if lost := _missing_events(prior, active, revisions):
            missing[key] = lost
        else:
            missing.pop(key, None)
    if not missing:
        return missing
    remaining = [
        item
        for item in items
        if item.course_id == course_id
        and item.kind not in _EVENT_KINDS
        and "announcement" in item.sources
        and ("assignment", _task_title(_escape_markdown(item.title))) not in required
    ]
    for row in expected:
        key = row.kind, row.title
        if not missing[key] or not row.excerpts or required[key] != 1:
            continue
        matches = [item for item in remaining if row.title in _former_notice_titles(item)]
        texts = {
            _escape_markdown(e.display_text)
            for item in matches
            for e in item.deadline_evidence
            if e.source == "announcement"
        }
        if row.excerpts <= texts:
            del missing[key]
            remaining = [item for item in remaining if item not in matches]
    return missing


def _pending_announcements(markdown: str, today: date) -> dict[str, list[_PendingNotice]]:
    """旧版清单只有课程链接和类别可辨认公告。已勾选的事件仅用来识别同日场次。"""
    _, begin, rest = markdown.partition(_BLOCK_BEGIN)
    managed, end, _ = rest.partition(_BLOCK_END)
    if not begin or not end:
        return {}
    pending: dict[str, list[_PendingNotice]] = {}
    oldest = today - timedelta(days=PAST_EVENT_RETENTION_DAYS)
    for block in re.split(r"(?m)(?=^- \[)", managed):
        line, _, detail = block.partition("\n")
        box = _CHECKBOX_LINE_RE.match(line)
        if not box or _CONTENT_MARK.search(line.rstrip()):
            continue
        if re.search(r"^  - 来源 · ", detail, re.M):
            continue
        body = box["body"].rstrip()
        checked = box["mark"].lower() == "x"
        row = _COURSE_ROW.fullmatch(_RELATIVE_TIME_RE.sub("", body, count=1))
        if not row or not (kind := _NOTICE_KINDS.get(row["badge"])):
            continue
        if checked and kind not in _EVENT_KINDS:
            continue
        try:
            day = date.fromisoformat(row["day"])
        except ValueError:
            day = None
        if kind in _EVENT_KINDS and day and day < oldest:
            continue
        relative = _RELATIVE_TIME_RE.search(body)
        clock = re.search(r"(\d\d:\d\d(?::\d\d)?) · ", relative[0]) if day and relative else None
        title = _notice_title(kind, row["title"])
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
        pending.setdefault(row["id"], []).append(
            _PendingNotice(kind, title, excerpts, day, checked, bool(clock), result_excerpt)
        )
    return pending


def pending_announcements(path: Path) -> dict[str, list[_PendingNotice]]:
    return _pending_announcements(_read_previous(path), date.today())


def announcement_keys(items: Collection[DueItem]) -> dict[str, NoticeKeys]:
    """按公告来源验收。汇入 To Do 或 Content 后，仍须有公告依据。"""
    result: dict[str, NoticeKeys] = {}
    for item in items:
        if "announcement" not in item.sources and (item.sources or item.kind not in _KIND_LABELS):
            continue
        kind = item.kind if item.kind in _EVENT_KINDS else "assignment"
        key = kind, _notice_title(kind, _escape_markdown(item.title))
        result.setdefault(item.course_id, Counter())[key] += 1
    return result


_CHECK_REVIEW = "旧勾选无法唯一对应当前任务，已保留未勾选，请核对课程和任务"


@dataclass(frozen=True)
class _SavedTask:
    key: str  # 内容标记或含链接、日期、类型的完整签名。手写行为空。
    course_id: str
    code: str
    title: str
    day: str
    checked: bool
    event: bool = False


def _manual_task(body: str) -> _SavedTask | None:
    """兼容旧手写完成行。缺失课程 ID 时，仅有明确日期才有可能匹配。"""
    codes = _COURSE_CODE_RE.findall(body)
    if len(codes) != 1 or "](" in body or "<!--" in body:
        return None
    dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", body)
    title = body.rsplit(" — ", 1)[-1].replace("**", "")
    title = _COURSE_CODE_RE.sub("", title).strip(" —-:：;；,，。.")
    title = re.sub(r"（已(?:提前)?完成）$", "", title)
    if not title:
        return None
    return _SavedTask(
        "", "", codes[0], _task_title(title), dates[0] if len(dates) == 1 else "", True
    )


def _saved_checks(markdown: str) -> tuple[list[_SavedTask], set[str], set[str]]:
    """恢复生成区的任务、交付步骤和未解决的归属提示。手写区不能伪造生成区勾选。"""
    rows: list[_SavedTask] = []
    steps: set[str] = set()
    pending: set[str] = set()
    before, begin, tail = markdown.partition(_BLOCK_BEGIN)
    block, end, after = tail.partition(_BLOCK_END)
    managed = block if begin and end else markdown
    manual = before + "\n" + after if begin and end else markdown
    for line in manual.splitlines():
        if (
            (match := _CHECKBOX_LINE_RE.match(line))
            and match["mark"].lower() == "x"
            and (task := _manual_task(match["body"]))
        ):
            rows.append(task)
    active = ""
    for line in managed.splitlines():
        if active and line.startswith("  - "):
            if line.startswith("  - **待核对**") and _CHECK_REVIEW in line:
                pending.add(active)
            if (
                _CONTENT_MARK.fullmatch(active)
                and (step := _CHECKBOX_LINE_RE.match(line[2:]))
                and step["mark"].lower() == "x"
            ):
                steps.add(f"{active} {step['body']}")
            continue
        active = ""
        match = _CHECKBOX_LINE_RE.match(line)
        if not match:
            continue
        body = match["body"].rstrip()
        tag = _CONTENT_MARK.search(body)
        if tag:
            body = body[: tag.start()].rstrip()
        signature = _ALIAS_NOTE_RE.sub("", _RELATIVE_TIME_RE.sub("", body, count=1))
        row = _COURSE_ROW.fullmatch(signature)
        if not row or (tag and tag[1] != row["id"]):
            continue
        active = tag[0] if tag else signature
        rows.append(
            _SavedTask(
                active,
                row["id"],
                row["course"],
                _task_title(row["title"]),
                row["day"],
                match["mark"].lower() == "x",
                row["badge"] in ("【测验】", "【考试】"),
            )
        )
    return rows, steps, pending


def _check_key(item: DueItem) -> str:
    return _content_marker(item) or _item_signature(item)


def _can_migrate_check(row: _SavedTask, item: DueItem, course_ids: set[str]) -> bool:
    """仅迁移能核对日期的旧勾选。已带内容 ID 的任务只认原 ID。"""
    if _CONTENT_MARK.fullmatch(row.key) or item.date_conflict:
        return False
    try:
        day = date.fromisoformat(row.day)
    except ValueError:
        return False
    if item.due_date != day and not (
        not item.due_date and item.due_window and item.due_window[0] <= day <= item.due_window[1]
    ):
        return False
    if row.course_id:
        return row.course_id == item.course_id and bool(_content_marker(item))
    # 兼容有日期的手写记录，仅限课程唯一的普通 To Do。
    return (
        course_ids == {item.course_id}
        and not item.content_id
        and item.kind == "task"
        and (not item.sources or item.sources == ("todo",))
    )


def _restore_checks(courses: list[Course], items: list[DueItem], previous: str) -> set[str]:
    """先认回唯一身份，再尝试一次旧格式迁移。歧义保留在条目上，供预览、JSON 和清单共用。"""
    rows, done, pending = _saved_checks(previous)
    old_keys = Counter(row.key for row in rows if row.key)
    keys = Counter(_check_key(t) for t in items)
    courses_by_code: dict[str, set[str]] = defaultdict(set)
    for course in courses:
        courses_by_code[course.code].add(course.bb_id)
    candidates: dict[tuple[str, str], list[DueItem]] = defaultdict(list)
    for item in items:
        candidates[item.course_code, _task_title(_escape_markdown(item.title))].append(item)
    old_titles = Counter((r.course_id, r.code, r.title) for r in rows if not r.event)
    for row in rows:
        if not row.checked:
            continue
        if row.key and keys[row.key]:
            if keys[row.key] == old_keys[row.key] == 1:
                done.add(row.key)
            else:
                pending.add(row.key)
            continue
        # 考试、测验和已有内容 ID 的记录不能按名字转给另一个任务。
        if row.event or not row.title:
            continue
        # 旧版本可能把多个阶段或交付物合成一行。旧勾选无法证明其中哪一项已完成。
        if (
            row.course_id
            and ("project" in row.title or row.title.startswith("未命名提交 · "))
            and not _CONTENT_MARK.fullmatch(row.key)
        ):
            for task in items:
                if (
                    task.course_id == row.course_id
                    and "announcement" in task.sources
                    and task.kind not in _EVENT_KINDS
                    and row.title in _former_notice_titles(task)
                    and _check_key(task) not in old_keys
                ):
                    pending.add(_check_key(task))
        matches = candidates[row.code, row.title]
        same = [t for t in matches if row.course_id == t.course_id] if row.course_id else matches
        for item in same or matches:
            key = _check_key(item)
            if key in old_keys or item.kind in _EVENT_KINDS:
                # 用户明确取消的勾选优先于手写区和其他历史条目。
                continue
            if (
                len(same) == 1
                and old_titles[row.course_id, row.code, row.title] == 1
                and _can_migrate_check(row, item, courses_by_code[row.code])
            ):
                done.add(key)
            else:
                pending.add(key)
    for i, item in enumerate(items):
        key = _check_key(item)
        reasons = tuple(r for r in item.review_reasons if r != _CHECK_REVIEW)
        if key in pending and key not in done:
            reasons += (_CHECK_REVIEW,)
        if reasons != item.review_reasons:
            items[i] = replace(item, review_reasons=reasons)
    return done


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
        names = {(code, _task_title(title)) for code, title in completed}
        items = [
            replace(t, review_reasons=(*t.review_reasons, _CHECK_REVIEW))
            if (t.course_code, _task_title(t.title)) in names and _check_key(t) not in done
            else t
            for t in items
        ]
    day = today or date.today()
    generated = generated_at or datetime.now().astimezone()
    grouped: dict[str, list[DueItem]] = defaultdict(list)
    for item in items:
        grouped[_bucket(item, day)].append(item)
    for bucket_items in grouped.values():
        bucket_items.sort(key=_sort_key)

    # 过期事件单独成区，汇总行也不把它算进「待办」，否则「测验 2 项」里混着考完的。
    past_events = grouped.get("past_events", [])
    kind_counts = Counter(
        item.kind
        for item in items
        if not _is_past_event(item, day) and ("announcement" in item.sources or not item.sources)
    )
    # 只统计公告整理出的待办，按 _KIND_LABELS 的固定顺序列出（测验 → 考试）。
    announcement_parts = [
        f"{label} {kind_counts[kind]} 项"
        for kind, label in _KIND_LABELS.items()
        if kind_counts[kind]
    ]
    lines = [
        "# Blackboard 待办",
        "",
        f"> 更新时间：{generated.strftime('%Y-%m-%d %H:%M')}（本地时间）",
        f"> 已检查 {len(courses)} 门课程，发现 {len(items) - len(past_events)} 项待办，按优先级和截止日期排列。",
    ]
    if announcement_parts:
        lines.append(f"> 其中公告里的{'、'.join(announcement_parts)}已一并作为待办列出。")
    if count := sum("content" in item.sources for item in items):
        lines.append(f"> 其中 {count} 项有 Content 来源。勾选仅记录个人进度，不代表已提交。")
    if past_events:
        lines.append(f"> 另有 {len(past_events)} 项公告里的测验/考试日期已过，列在最后仅供回看。")
    if failed:
        lines.append(f"> 注意：{failed} 门课程抓取失败，结果可能不完整。")
    if items:
        lines.append("> 完成一项就在前面打勾（`- [ ]` → `- [x]`），下次同步会保留完成状态。")
    if conflict_count(items):
        lines.append(
            "> 括号里的「公告称 …」表示 To Do 名称与公告写法对不上，两个名字都来自 Blackboard。"
        )
    lines.append("")

    if event_changes:
        lines.extend(["## 测验与考试变更", ""])
        for course in courses:
            label = _escape_markdown(course.code or course.title)
            for change in event_changes.get(course.bb_id, ()):
                old = str(change.old_date or "原日期未注明")
                new = "已取消" if change.cancelled else str(change.new_date or "新日期待确认")
                lines.append(
                    f"- {label} · {_escape_markdown(change.title)} · {old} → {new}"
                    f" · {_escape_markdown(change.text)}"
                )
        lines.append("")

    if not items:
        if failed:
            lines.extend(["本次未读取到待办，但由于部分课程抓取失败，结果可能不完整。", ""])
        elif event_changes:
            lines.extend(["请核对以上变更，当前没有其他待办。", ""])
        else:
            lines.extend(["## Congratulations! 🎉", "", "当前没有待办事项。", ""])
        return "\n".join(lines)

    for bucket in _BUCKET_ORDER:
        bucket_items = grouped.get(bucket, [])
        if not bucket_items:
            continue
        lines.append(f"## {_BUCKET_LABELS[bucket]}（{len(bucket_items)}）")
        lines.append("")
        for item in bucket_items:
            due = display_date(item)
            marker = _content_marker(item)
            course_url = (
                f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={item.course_id}"
            )
            label = kind_label(item.kind)
            badge = f"【{label}】" if label else ""
            checked = _check_key(item) in done
            box = "[x]" if checked else "[ ]"
            title = _escape_markdown(display_title(item))
            relative = _escape_markdown(relative_due(item, day))
            if item.date_conflict:
                relative = "截止时间冲突，日期仅供排序"
            elif item.due_time:
                relative = f"{item.due_time} · {relative}"
            if item.year_unverified:
                relative = f"年份为推断 · {relative}"
            suffix = f"（{relative}）" if relative != due else ""
            lines.append(
                f"- {box} **{due}**{suffix} — "
                f"[{_escape_markdown(item.course_label)}]({course_url}) — "
                f"{badge}{title}" + (f" {marker}" if marker else "")
            )
            if "content" in item.sources:
                lines.extend(_content_details(item, marker, done))
            elif "grades" in item.sources:
                lines.append("  - 来源 · " + "、".join(SOURCE_NAMES[key] for key in item.sources))
            if item.review_reasons:
                lines.append(
                    "  - **待核对** · " + "，".join(map(_escape_markdown, item.review_reasons))
                )
            for e in item.deadline_evidence:
                if (
                    item.date_conflict
                    or (e.source == "todo" and item.needs_review)
                    or e.source in ("grades", "detail", "columns", "announcement")
                ):
                    lines.append(
                        f"  - {SOURCE_NAMES[e.source]} · {_escape_markdown(e.display_text)}"
                    )
        lines.append("")
    return "\n".join(lines)


#: 头部「更新时间」行的前缀；比较内容是否变化时先把它去掉。
_UPDATE_LINE_PREFIX = "> 更新时间："


def _without_timestamp(text: str) -> str:
    """去掉头部的更新时间行，用于判断待办内容本身有没有变化。"""
    return "\n".join(line for line in text.splitlines() if not line.startswith(_UPDATE_LINE_PREFIX))


_LEGACY_MANAGED_LINE_RE = re.compile(
    r"^- \[[ xX]\] \*\*(?:\d{4}-\d{2}-\d{2}|日期未知)\*\*（.*?） — \[[^\]]*\]\([^)]*\) — "
)
_LEGACY_BUCKET_RE = re.compile(
    r"^## (?:已逾期|今天|明天|未来 7 天|之后|日期未知|已过期事件)（\d+）$"
)
_LEGACY_MANAGED_PREFIXES = (
    "# Blackboard 待办",
    "# 课程待办",
    "> 更新时间：",
    "> 已检查 ",
    "> 其中公告里的",
    "> 另有 ",
    "> 注意：",
    "> 完成一项就在前面打勾",
    "> 括号里的「公告称",
)


def _legacy_manual_content(previous: str) -> str:
    """从没有生成区标记的旧版 due.md 里挑出用户手写内容。

    旧版文件没有标记，只能按生成格式逐行剔除：标题、摘要行、分组标题和标准待办行
    丢掉，其余内容（手写章节、排期、完成记录）全部保留。迁移只发生一次，之后靠
    生成区标记精确切分。
    """
    kept: list[str] = []
    for line in previous.splitlines():
        stripped = line.strip()
        if stripped.startswith(_LEGACY_MANAGED_PREFIXES):
            continue
        if _LEGACY_BUCKET_RE.match(stripped):
            continue
        if stripped == "## Congratulations! 🎉":
            continue
        if _LEGACY_MANAGED_LINE_RE.match(stripped):
            continue
        kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def _manual_content(previous: str) -> str:
    """取出上一版 due.md 里生成区之外、需要原样保留的内容。"""
    if not previous.strip():
        return ""
    begin = previous.find(_BLOCK_BEGIN)
    end = previous.find(_BLOCK_END)
    if begin != -1 and end > begin:
        before = previous[:begin].rstrip()
        after = previous[end + len(_BLOCK_END) :].strip()
        manual = f"{before}\n\n{after}".strip()
    else:
        manual = _legacy_manual_content(previous)
    manual = manual.replace(_MANUAL_NOTE, "").strip()
    return manual


def _covers_previous(previous: str, course_ids: set[str]) -> bool:
    """新文件记录包括空课程在内的 ID。旧文件从摘要和生成行恢复可核对的范围。"""
    _, begin, rest = previous.partition(_BLOCK_BEGIN)
    managed = rest.partition(_BLOCK_END)[0] if begin else previous
    marker = re.search(r"^<!-- bb-sync:courses (.*?) -->$", managed, re.MULTILINE)
    if marker and not set(marker[1].split()) <= course_ids:
        return False

    count = re.search(r"^> 已检查 (\d+) 门课程", managed, re.MULTILINE)
    if count and int(count[1]) > len(course_ids):
        return False
    for line in managed.splitlines():
        if _LEGACY_MANAGED_LINE_RE.match(line.strip()):
            course = re.search(r"\?type=Course&id=(_\d+_1)\)", line)
            if not course or course[1] not in course_ids:
                return False
    return True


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
    previous = _read_previous(path)
    course_ids = {c.bb_id for c in courses}
    if not _covers_previous(previous, course_ids):
        return DueFileStatus.SKIPPED_SCOPE
    # 扫描期间清单可能已更新，落盘前重新核对。用户已勾选的撤下任务可以正常退出清单。
    current = {(t.course_id, t.content_id): t for t in items if t.content_id}
    for course, pending in _pending_content(previous).items():
        for content_id, old in pending.items():
            item = current.get((course, content_id))
            if item is None or old.reduced(item, merged=True):
                return DueFileStatus.SKIPPED_INCOMPLETE
    for course, expected in _pending_announcements(previous, today or date.today()).items():
        if missing_announcements(course, expected, items, (event_changes or {}).get(course, ())):
            return DueFileStatus.SKIPPED_INCOMPLETE
    done = _restore_checks(courses, items, previous)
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
    managed = f"{_BLOCK_BEGIN}\n{content.rstrip()}\n{scope}\n{_BLOCK_END}"
    manual = _manual_content(previous)
    if manual:
        managed = f"{managed}\n\n{_MANUAL_NOTE}\n\n{manual}"
    managed += "\n"
    if previous and _without_timestamp(previous) == _without_timestamp(managed):
        return DueFileStatus.UNCHANGED
    try:
        _replace_file(path, managed)
    except OSError as exc:
        raise BbSyncError(f"无法更新待办 {path}（{exc}）") from exc
    return DueFileStatus.WRITTEN


__all__ = [
    "build_due_markdown",
    "display_date",
    "kind_label",
    "merge_due_items",
    "merge_grade_deadlines",
    "relative_due",
    "sort_due_items",
    "update_due_markdown",
    "write_due_markdown",
]
