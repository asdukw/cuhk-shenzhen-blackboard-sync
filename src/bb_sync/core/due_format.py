"""待办清单的标记、签名、转义及生成区行格式，供渲染和历史核对共用。"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from bb_sync.blackboard.models import BASE, DueItem
from bb_sync.core.deadline_time import SOURCE_NAMES
from bb_sync.core.due_identity import KIND_LABELS, kind_label, task_title
from bb_sync.core.project import project_stage

#: due.md 里复选框行的形状：``- [ ] …`` / ``- [x] …``。
CHECKBOX_LINE_RE = re.compile(r"^- \[(?P<mark>[ xX])\] (?P<body>.*)$")

# 时间说明可能直接引用含括号的原句。生成时正文里的方括号已转义，以课程链接为界。
RELATIVE_TIME_RE = re.compile(r"(?<=\*\*)（.*?）(?= — \[)")

#: 来源分歧注记（如「（公告称 Homework assignment 4）」）；只是展示信息，
#: 不参与勾选签名，否则公告措辞一变，已勾选的条目就会复位。
ALIAS_NOTE_RE = re.compile(r"（公告称 [^）]*）")

#: 生成区边界。同步只替换这两个标记之间的内容，标记之外的笔记和手动待办原样保留。
BLOCK_BEGIN = "<!-- bb-sync:begin -->"
BLOCK_END = "<!-- bb-sync:end -->"
MANUAL_NOTE = "<!-- 以下为手动维护内容，bb-sync 同步时不会覆盖 -->"
#: 头部「更新时间」行的前缀；比较内容是否变化时先把它去掉。
UPDATE_LINE_PREFIX = "> 更新时间："

# Content 的条目 ID 独立于标题和截止日期，老师改期或重命名不会重置勾选。
CONTENT_MARK = re.compile(r"<!-- bb-sync:item ([A-Za-z0-9_]+) ([A-Za-z0-9_]+) -->$")

# 旧文件没有内容 ID 的任务也有课程链接。不能丢掉学期信息后再用课程代码猜。
COURSE_ROW = re.compile(
    r"^\*\*(?P<day>[^*]+)\*\* — \[(?P<course>.*?)\]\("
    + re.escape(BASE)
    + r"/webapps/blackboard/execute/launcher\?type=Course&id=(?P<id>[A-Za-z0-9_]+)\) — "
    r"(?P<badge>【(?:作业|测验|考试)】)?(?P<title>.+)$"
)

NOTICE_KINDS = {f"【{label}】": kind for kind, label in KIND_LABELS.items()}

# 旧清单中只有独立评分行的首条明细恰好是这个来源。混合来源仍归原任务。
GRADE_ONLY_LINE = "  - 来源 · " + SOURCE_NAMES["grades"]
GRADE_KEY_PREFIX = "grades:"

CHECK_REVIEW = "旧勾选无法唯一对应当前任务，已保留未勾选，请核对课程和任务"


def escape_markdown(text: str) -> str:
    """转义会改变 Markdown 结构的常见字符，同时保留可读标题。"""
    text = re.sub(r"\s+", " ", text).strip().replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_\[\]])", r"\\\1", text)


def content_marker(item: DueItem) -> str:
    marker = f"<!-- bb-sync:item {item.course_id} {item.content_id} -->"
    return marker if CONTENT_MARK.fullmatch(marker) else ""


def course_and_title(item: DueItem, title: str) -> str:
    """正文的标题可带别名，勾选签名只用基础标题。两者的课程链接和类型标记必须一致。"""
    course_url = f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={item.course_id}"
    label = kind_label(item.kind)
    badge = f"【{label}】" if label else ""
    return f"[{escape_markdown(item.course_label)}]({course_url}) — {badge}{escape_markdown(title)}"


def _item_signature(item: DueItem) -> str:
    """条目的稳定签名：日期 + 课程 + 标题，不含随日期变化的相对时间。

    用户在 due.md 里勾选后，下次运行靠它认回同一条待办并保留 ``[x]``。
    """
    due = item.due_date.isoformat() if item.due_date else "日期未知"
    return f"**{due}** — {course_and_title(item, item.title)}"


def check_key(item: DueItem) -> str:
    if marker := content_marker(item):
        return marker
    signature = _item_signature(item)
    return GRADE_KEY_PREFIX + signature if item.sources == ("grades",) else signature


def former_notice_titles(item: DueItem) -> set[str]:
    """只用于比对旧清单，不参与当前任务的去重和勾选转移。"""
    title = task_title(escape_markdown(item.title))
    # 旧版将中文编号作业当成未命名提交。只在原句明确出现该编号时允许升级。
    if title.startswith("作业"):
        return {
            task_title(escape_markdown("未命名提交 · " + e.text))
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


def conflict_dates(detail: str, source: str) -> list[tuple[date, str]]:
    """仅读取生成区的结构化冲突说明。摘录中的发布日期、其他来源的日期均不计入。"""
    header = "  - **待核对** · 截止时间冲突，"
    line = next((s for s in detail.splitlines() if s.startswith(header)), "")
    stamps: dict[date, set[str]] = defaultdict(set)
    for stamp, clock in re.findall(
        "，"
        + re.escape(SOURCE_NAMES[source])
        + r" (\d{4}-\d\d-\d\d)(?: (\d\d:\d\d(?::\d\d)?))?(?=，|$)",
        line,
    ):
        try:
            stamps[date.fromisoformat(stamp)].add(clock)
        except ValueError:
            continue
    result = []
    for day, times in stamps.items():
        # 无时刻与同日明确时刻可以共存。同一分钟的粗细两种写法只算一次。
        seconds = {t[:5] for t in times if len(t) > 5}
        for clock in sorted(times):
            if (clock or len(times) == 1) and clock not in seconds:
                result.append((day, clock))
    return result


def managed_content(markdown: str) -> str:
    """只有边界齐全的生成区才能作为上次扫描的依据。"""
    _, begin, rest = markdown.partition(BLOCK_BEGIN)
    managed, end, _ = rest.partition(BLOCK_END)
    return managed if begin and end else ""


@dataclass(frozen=True)
class ManagedRow:
    """生成区内一条任务及其明细。保留标题中的别名，由各来源按自身规则识别。"""

    course_id: str
    course: str
    badge: str
    title: str
    day: date | None
    relative: str
    checked: bool
    marker_course_id: str
    content_id: str
    detail: str


def managed_rows(markdown: str) -> Iterator[ManagedRow]:
    """提取带课程链接的任务，每个顶层复选框开始一个新块。"""
    managed = managed_content(markdown)
    for block in re.split(r"(?m)(?=^- \[)", managed):
        line, _, detail = block.partition("\n")
        if not (box := CHECKBOX_LINE_RE.match(line)):
            continue
        body = box["body"].rstrip()
        tag = CONTENT_MARK.search(body)
        if tag:
            body = body[: tag.start()].rstrip()
        row = COURSE_ROW.fullmatch(RELATIVE_TIME_RE.sub("", body, count=1))
        if not row:
            continue
        try:
            day = date.fromisoformat(row["day"])
        except ValueError:
            day = None
        relative = RELATIVE_TIME_RE.search(body)
        yield ManagedRow(
            course_id=row["id"],
            course=row["course"],
            badge=row["badge"] or "",
            title=row["title"],
            day=day,
            relative=relative[0] if relative else "",
            checked=box["mark"] != " ",
            marker_course_id=tag[1] if tag else "",
            content_id=tag[2] if tag else "",
            detail=detail,
        )
