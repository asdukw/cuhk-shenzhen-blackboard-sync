"""把课程 Due / To Do 数据渲染为按优先级排列的 ``due.md``。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile

from bb_sync.blackboard.models import BASE, Course, DueItem
from bb_sync.core.errors import BbSyncError

#: 分组顺序就是学生处理任务的优先级；「已过期事件」只是留档回看，所以排最后。
_BUCKET_ORDER = ("overdue", "today", "tomorrow", "next_7_days", "future", "unknown", "past_events")
_BUCKET_LABELS = {
    "overdue": "已逾期",
    "today": "今天",
    "tomorrow": "明天",
    "next_7_days": "未来 7 天",
    "future": "之后",
    "unknown": "日期未知",
    "past_events": "已过期事件",
}

#: 非普通任务的待办类型标签（来自公告）；顺序即汇总文案里的出现顺序。
#: ``assignment`` 是公告里推断出的作业 deadline，和 To Do 模块的普通任务区分开。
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


def _bucket(item: DueItem, today: date) -> str:
    """按剩余时间归类；无法解析日期的任务放最后，避免被误判成低优先级。"""
    if item.due_date is None:
        return "unknown"
    if _is_past_event(item, today):
        return "past_events"
    if item.due_date < today:
        return "overdue"
    if item.due_date == today:
        return "today"
    if item.due_date == today + timedelta(days=1):
        return "tomorrow"
    if item.due_date <= today + timedelta(days=7):
        return "next_7_days"
    return "future"


def relative_due(item: DueItem, today: date) -> str:
    """生成截止日期旁的中文提示。"""
    if item.due_date is None:
        return item.due_text or "日期未知"
    delta = (item.due_date - today).days
    if delta < 0:
        # 逾期的作业 / To Do 是「还没交」，公告里的测验 / 考试是「已经考过」，措辞分开。
        return f"已过 {-delta} 天" if item.kind in _EVENT_KINDS else f"逾期 {-delta} 天"
    if delta == 0:
        return "今天"
    if delta == 1:
        return "明天"
    return f"还有 {delta} 天"


def _escape_markdown(text: str) -> str:
    """转义会改变 Markdown 结构的常见字符，同时保留可读标题。"""
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"([\\`*_\[\]])", r"\\\1", text)


def _sort_key(item: DueItem) -> tuple[date, str, str]:
    return (item.due_date or date.max, item.course_label, item.title)


def sort_due_items(items: list[DueItem]) -> list[DueItem]:
    """按截止日期、课程和任务名返回稳定排序的新列表。"""
    return sorted(items, key=_sort_key)


#: 标题分词：拉丁字母串与数字。中文标题走子串包含，见 :func:`_same_event`。
_TITLE_TOKEN_RE = re.compile(r"[a-z]+|\d+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

#: 不承载区分度的词，比较「是不是同一件事」时忽略。
_TITLE_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "be",
        "by",
        "deadline",
        "due",
        "for",
        "in",
        "is",
        "new",
        "of",
        "on",
        "release",
        "released",
        "reminder",
        "the",
        "to",
        "update",
        "updated",
    }
)


def _title_tokens(text: str) -> set[str]:
    """标题里可用于判重的实义词；纯数字不算（「HW 2」与「Quiz 2」不是同一件事）。"""
    return {
        token
        for token in _TITLE_TOKEN_RE.findall(text.casefold())
        if token not in _TITLE_STOPWORDS and not token.isdigit()
    }


def _compact(text: str) -> str:
    """去掉空格与标点，便于中文标题做包含判断。"""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", text.casefold())


#: 标题里的编号；作业 / 考试的序号通常是 1-2 位（``Assignment 5``、``HW4``）。
_TITLE_NUMBER_RE = re.compile(r"\d{1,2}")


def _title_identity(title: str) -> tuple[int | None, set[str]]:
    """把标题归一为「编号 + 主题词」，用于判断两个来源的分歧是否实质。"""
    numbers = _TITLE_NUMBER_RE.findall(title)
    number = int(numbers[0]) if numbers else None
    return number, _title_tokens(title)


def _titles_conflict(left: str, right: str) -> bool:
    """两个来源对同一件事的叫法是否构成实质分歧（纯措辞差异不算）。

    有编号的一律比编号：``HW4`` 与 ``Homework assignment 4`` 是同一份作业，
    ``Assignment 5`` 与 ``Homework assignment 4`` 不是。双方都没有编号时才退回主题词
    交集；中文标题用去标点后的包含判断。
    """
    left_number, left_tokens = _title_identity(left)
    right_number, right_tokens = _title_identity(right)
    if left_number is not None and right_number is not None:
        return left_number != right_number
    if _CJK_RE.search(left) or _CJK_RE.search(right):
        a, b = _compact(left), _compact(right)
        return not (a and b and (a in b or b in a))
    return not (left_tokens & right_tokens)


#: 作业 / 项目关键词；用于判断两个标题是否在说同一类对象。允许紧跟编号（``HW4``）。
_ASSIGNMENT_WORD_RE = re.compile(
    r"\b(?:homework|hw|assignment|project|lab|problem\s+set|pset)\d*\b", re.IGNORECASE
)


def _titles_same_assignment(left: str, right: str) -> bool:
    """两个标题都是作业类说法且编号相同 → 同一件事（``HW4`` 与 ``Homework assignment 4``）。"""
    if not (_ASSIGNMENT_WORD_RE.search(left) and _ASSIGNMENT_WORD_RE.search(right)):
        return False
    left_number, _ = _title_identity(left)
    right_number, _ = _title_identity(right)
    return left_number is not None and left_number == right_number


def _same_event(left: DueItem, right: DueItem) -> bool:
    """同一课程、同一天、标题指向同一件事 → 视为重复条目。"""
    same_course = bool(
        (left.course_id and left.course_id == right.course_id)
        or (left.course_code and left.course_code == right.course_code)
    )
    if not same_course or left.due_date is None or left.due_date != right.due_date:
        return False
    if _titles_same_assignment(left.title, right.title):
        return True
    if _CJK_RE.search(left.title) or _CJK_RE.search(right.title):
        a, b = _compact(left.title), _compact(right.title)
        return bool(a and b and (a in b or b in a))
    return bool(_title_tokens(left.title) & _title_tokens(right.title))


def merge_due_items(todo_items: list[DueItem], announcement_items: list[DueItem]) -> list[DueItem]:
    """合并 To Do 模块与公告推断的待办。

    To Do 模块是站点的原生数据（日期、逾期状态都来自 Blackboard），同一件事以它为准；
    但公告里的叫法可能与 To Do 标题对不上（教务也会把作业容器的名字贴错），这时不再
    丢弃公告条目，而是把公告标题记进 ``aliases``，由 ``due.md`` 显式标注分歧。
    公告条目只在没有对应 To Do 时作为独立待办补进来。
    """
    merged: list[DueItem] = []
    remaining = list(announcement_items)
    for todo in todo_items:
        aliases = list(todo.aliases)
        leftovers: list[DueItem] = []
        for announcement in remaining:
            if not _same_event(announcement, todo):
                leftovers.append(announcement)
                continue
            title = announcement.title.strip()
            if title and _titles_conflict(todo.title, title) and title not in aliases:
                aliases.append(title)
        remaining = leftovers
        merged.append(
            todo if tuple(aliases) == todo.aliases else replace(todo, aliases=tuple(aliases))
        )
    merged.extend(remaining)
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

#: 行内的相对时间（如「还有 3 天」）；每天都会变，不参与勾选状态的匹配。
_RELATIVE_TIME_RE = re.compile(r"（[^）]*）")

#: 来源分歧注记（如「（公告称 Homework assignment 4）」）；只是展示信息，
#: 不参与勾选签名，否则公告措辞一变，已勾选的条目就会复位。
_ALIAS_NOTE_RE = re.compile(r"（公告称 [^）]*）")

#: 生成区边界。同步只替换这两个标记之间的内容，标记之外的笔记和手动待办原样保留。
_BLOCK_BEGIN = "<!-- bb-sync:begin -->"
_BLOCK_END = "<!-- bb-sync:end -->"
_MANUAL_NOTE = "<!-- 以下为手动维护内容，bb-sync 同步时不会覆盖 -->"
_COURSES_MARKER_RE = re.compile(r"^<!-- bb-sync:courses (.*?) -->$", re.MULTILINE)
_COURSE_ID_LINK_RE = re.compile(r"\?type=Course&id=(_[0-9A-Za-z]+_1)\)")


class DueWriteStatus(StrEnum):
    """``due.md`` 写入结果，区分实际更新、内容未变与防覆盖保护跳过。"""

    WRITTEN = "written"
    UNCHANGED = "unchanged"
    SKIPPED_SCOPE = "skipped_scope"
    SKIPPED_INCOMPLETE = "skipped_incomplete"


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


@dataclass(frozen=True)
class _CheckedEntries:
    """上一版 due.md 里的完成状态：精确签名 + 可用于模糊匹配的「课程 + 标题」。"""

    signatures: frozenset[str]
    tasks: tuple[tuple[str, str], ...]


#: 手写完成项里的课程代码（MDS5110、DDA5002…）。
_COURSE_CODE_RE = re.compile(r"\b[A-Z]{3,4}\d{4}[A-Z]?\b")

#: 行尾的补充说明（「已提前完成」「12-11 截止」），匹配标题时去掉。
_TRAILING_NOTE_RE = re.compile(r"\s*（[^）]*）\s*$")

#: 类型徽标（【作业】【考试】）。
_BADGE_RE = re.compile(r"^\s*【[^】]*】\s*")

#: 事件类词；用来避免「Quiz 2」和「Homework 2」因为编号相同被误认成同一件事。
_QUIZ_EXAM_WORD_RE = re.compile(r"\b(?:quiz|exam|midterm|final)\w*|测验|考试", re.IGNORECASE)


def _checked_task(body: str) -> tuple[str, str] | None:
    """从一条已勾选行里抽出「课程 + 标题」，供旧版/手写格式的完成项匹配。"""
    course_match = _COURSE_CODE_RE.search(body)
    if not course_match:
        return None
    course = course_match.group(0).upper()
    title = body.rsplit(" — ", 1)[-1] if " — " in body else body
    title = _BADGE_RE.sub("", title)
    title = re.sub(r"\*\*(.*?)\*\*", r"\1", title)
    title = _COURSE_CODE_RE.sub("", title)
    while True:
        stripped = _TRAILING_NOTE_RE.sub("", title).strip(" —-:：;；,，。.")
        if stripped == title:
            break
        title = stripped
    title = title.strip(" —-:：;；,，。.")
    if not title:
        return None
    return course, title


def _checked_entries(markdown: str) -> _CheckedEntries:
    """从现有 due.md 读出已勾选条目，同时保留可模糊匹配的手写完成记录。"""
    done: set[str] = set()
    tasks: list[tuple[str, str]] = []
    for line in markdown.splitlines():
        match = _CHECKBOX_LINE_RE.match(line)
        if not match or match.group("mark").lower() != "x":
            continue
        body = _RELATIVE_TIME_RE.sub("", match.group("body"), count=1)
        body = _ALIAS_NOTE_RE.sub("", body)
        done.add(body)
        task = _checked_task(body)
        if task is not None:
            tasks.append(task)
    return _CheckedEntries(frozenset(done), tuple(dict.fromkeys(tasks)))


def _same_checked_task(course: str, title: str, item: DueItem) -> bool:
    """手写完成项与本次待办是否指同一件事（课程 + 编号 / 主题词）。"""
    if item.course_code and course.upper() != item.course_code.upper():
        return False
    left_assignment = bool(_ASSIGNMENT_WORD_RE.search(title))
    right_assignment = bool(_ASSIGNMENT_WORD_RE.search(item.title))
    left_event = bool(_QUIZ_EXAM_WORD_RE.search(title))
    right_event = bool(_QUIZ_EXAM_WORD_RE.search(item.title))
    if (left_assignment and right_event) or (left_event and right_assignment):
        return False
    left_number, left_tokens = _title_identity(title)
    right_number, right_tokens = _title_identity(item.title)
    if left_number is not None and right_number is not None:
        return left_number == right_number
    compact_left, compact_right = _compact(title), _compact(item.title)
    if (
        compact_left
        and compact_right
        and (compact_left in compact_right or compact_right in compact_left)
    ):
        return True
    return bool(left_tokens & right_tokens)


def _matches_checked(item: DueItem, tasks: Collection[tuple[str, str]]) -> bool:
    """本次待办是否在上一版里被手写标记为完成。"""
    return any(_same_checked_task(course, title, item) for course, title in tasks)


def build_due_markdown(
    courses: list[Course],
    items: list[DueItem],
    *,
    failed: int = 0,
    today: date | None = None,
    generated_at: datetime | None = None,
    done: Collection[str] = (),
    completed: Collection[tuple[str, str]] = (),
) -> str:
    """生成全局 ``due.md`` 文本。

    输出按「已逾期 → 今天 → 明天 → 未来 7 天 → 之后 → 日期未知 → 已过期事件」排序；
    同一分组内再按日期、课程和任务名稳定排序。

    ``done`` 是已勾选条目的签名集合（见 :func:`_item_signature`），``completed`` 是从
    手写完成项里抽出的「课程 + 标题」。两者任一命中都会渲染成 ``- [x]``；调用方通常
    从上一版 due.md 里读出它们，从而跨次同步保留完成状态。
    """
    day = today or date.today()
    generated = generated_at or datetime.now().astimezone()
    grouped: dict[str, list[DueItem]] = defaultdict(list)
    for item in items:
        grouped[_bucket(item, day)].append(item)
    for bucket_items in grouped.values():
        bucket_items.sort(key=_sort_key)

    # 过期事件单独成区，汇总行也不把它算进「待办」，否则「测验 2 项」里混着考完的。
    past_events = grouped.get("past_events", [])
    kind_counts = Counter(item.kind for item in items if not _is_past_event(item, day))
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
        f"> 已检查 {len(courses)} 门课程，发现 {len(items)} 项待办；按优先级和截止日期排列。",
    ]
    if announcement_parts:
        lines.append(f"> 其中公告里的{'、'.join(announcement_parts)}已一并作为待办列出。")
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

    if not items:
        if failed:
            lines.extend(["本次未读取到待办，但由于部分课程抓取失败，结果可能不完整。", ""])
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
            due = item.due_date.isoformat() if item.due_date else "日期未知"
            course_url = (
                f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={item.course_id}"
            )
            label = kind_label(item.kind)
            badge = f"【{label}】" if label else ""
            box = (
                "[x]"
                if _item_signature(item) in done or _matches_checked(item, completed)
                else "[ ]"
            )
            title = _escape_markdown(display_title(item))
            lines.append(
                f"- {box} **{due}**（{relative_due(item, day)}） — "
                f"[{_escape_markdown(item.course_label)}]({course_url}) — "
                f"{badge}{title}"
            )
        lines.append("")
    return "\n".join(lines)


#: 头部「更新时间」行的前缀；比较内容是否变化时先把它去掉。
_UPDATE_LINE_PREFIX = "> 更新时间："


def _without_timestamp(text: str) -> str:
    """去掉头部的更新时间行，用于判断待办内容本身有没有变化。"""
    return "\n".join(line for line in text.splitlines() if not line.startswith(_UPDATE_LINE_PREFIX))


_LEGACY_MANAGED_LINE_RE = re.compile(
    r"^- \[[ xX]\] \*\*(?:\d{4}-\d{2}-\d{2}|日期未知)\*\*（[^）]*） — \[[^\]]*\]\([^)]*\) — "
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


def _split_manual_content(previous: str) -> tuple[str, str]:
    """拆分上一版 due.md 中生成区之前与之后的手写内容。"""
    if not previous.strip():
        return "", ""
    begin = previous.find(_BLOCK_BEGIN)
    end = previous.find(_BLOCK_END)
    if begin != -1 and end > begin:
        before = previous[:begin].rstrip()
        after = previous[end + len(_BLOCK_END) :].replace(_MANUAL_NOTE, "").strip()
        return before, after
    manual = _legacy_manual_content(previous).replace(_MANUAL_NOTE, "").strip()
    return "", manual


def covers_previous_courses(
    previous: str,
    course_ids: Collection[str],
    *,
    ignored_course_ids: Collection[str] = (),
) -> bool:
    """判断本次扫描课程范围是否覆盖原 ``due.md`` 中的课程，避免缩小范围时误删其他课程待办。

    ``ignored_course_ids`` 用于放行已被用户显式退役的课程，避免退役课程后无法更新清单。
    """
    if not previous.strip():
        return True
    _, begin, tail = previous.partition(_BLOCK_BEGIN)
    managed = tail.partition(_BLOCK_END)[0] if begin else previous
    allowed = set(course_ids) | set(ignored_course_ids)

    marker = _COURSES_MARKER_RE.search(managed)
    if marker is not None:
        previous_ids = set(marker.group(1).split())
        return previous_ids <= allowed

    count_match = re.search(r"^> 已检查 (\d+) 门课程", managed, re.MULTILINE)
    if count_match and int(count_match.group(1)) > len(allowed):
        return False
    for line in managed.splitlines():
        if _LEGACY_MANAGED_LINE_RE.match(line.strip()):
            course_match = _COURSE_ID_LINK_RE.search(line)
            if not course_match or course_match.group(1) not in allowed:
                return False
    return True


def _read_previous(path: Path) -> str:
    """读取现有 ``due.md``；文件不存在返回空串，读取失败直接报错避免误覆盖。"""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        raise BbSyncError(f"无法读取原待办，未写入 {path}（{exc}）") from exc


def _replace_file(path: Path, content: str) -> None:
    """同目录写完临时文件再原子替换，避免写入中断留下残缺 ``due.md``。"""
    resolved = path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    pending: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", dir=resolved.parent, encoding="utf-8", delete=False
        ) as tmp:
            pending = Path(tmp.name)
            tmp.write(content)
        if resolved.exists():
            pending.chmod(resolved.stat().st_mode)
        pending.replace(resolved)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def update_due_markdown(
    path: Path,
    courses: list[Course],
    items: list[DueItem],
    *,
    failed: int = 0,
    retired_course_ids: Collection[str] = (),
    today: date | None = None,
    generated_at: datetime | None = None,
) -> DueWriteStatus:
    """带防覆盖保护地更新 ``due.md``。

    保护两条原则：
    1. 若已有 ``due.md`` 且本次课程范围未覆盖原清单中的其他课程（如 ``--course`` 单课同步），
       跳过写入以保留其他课程条目、已勾选 ``- [x]`` 与手写备忘；
    2. 若已有 ``due.md`` 且本次扫描存在真实的页面/网络读取失败，跳过写入不破坏原清单。
    """
    if not courses:
        return DueWriteStatus.SKIPPED_INCOMPLETE
    previous = _read_previous(path)
    if failed and previous.strip():
        return DueWriteStatus.SKIPPED_INCOMPLETE

    course_ids = {course.bb_id for course in courses}
    if not covers_previous_courses(previous, course_ids, ignored_course_ids=retired_course_ids):
        return DueWriteStatus.SKIPPED_SCOPE

    checked = _checked_entries(previous)
    content = build_due_markdown(
        courses,
        items,
        failed=failed,
        today=today,
        generated_at=generated_at,
        # 用户在上一版里勾选的条目，重新生成时保持 [x]
        done=checked.signatures,
        completed=checked.tasks,
    )
    scope_line = f"<!-- bb-sync:courses {' '.join(sorted(course_ids))} -->"
    managed = f"{_BLOCK_BEGIN}\n{content.rstrip()}\n{scope_line}\n{_BLOCK_END}"
    before, after = _split_manual_content(previous)
    if before:
        managed = f"{before}\n\n{managed}"
    if after:
        managed = f"{managed}\n\n{_MANUAL_NOTE}\n\n{after}"
    managed += "\n"
    if previous and _without_timestamp(previous) == _without_timestamp(managed):
        return DueWriteStatus.UNCHANGED
    try:
        _replace_file(path, managed)
    except OSError as exc:
        raise BbSyncError(f"无法更新待办 {path}（{exc}）") from exc
    return DueWriteStatus.WRITTEN


def write_due_markdown(
    path: Path,
    courses: list[Course],
    items: list[DueItem],
    *,
    failed: int = 0,
    retired_course_ids: Collection[str] = (),
    today: date | None = None,
    generated_at: datetime | None = None,
) -> bool:
    """写入 ``due.md``；父目录不存在时自动创建。返回是否真的写了文件。

    内容（除更新时间外）和现有文件一样，或触发防覆盖保护跳过时返回 False。
    """
    status = update_due_markdown(
        path,
        courses,
        items,
        failed=failed,
        retired_course_ids=retired_course_ids,
        today=today,
        generated_at=generated_at,
    )
    return status == DueWriteStatus.WRITTEN


__all__ = [
    "DueWriteStatus",
    "build_due_markdown",
    "covers_previous_courses",
    "kind_label",
    "merge_due_items",
    "relative_due",
    "sort_due_items",
    "update_due_markdown",
    "write_due_markdown",
]
