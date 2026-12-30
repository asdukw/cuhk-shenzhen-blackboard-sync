"""读取和迁移旧清单，核对扫描范围与缺失项，并恢复任务和交付步骤的勾选。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from bb_sync.blackboard.models import Course, DueItem, EventChange
from bb_sync.core.deadline_time import dates_for
from bb_sync.core.due_format import (
    ALIAS_NOTE_RE,
    BLOCK_BEGIN,
    BLOCK_END,
    CHECK_REVIEW,
    CHECKBOX_LINE_RE,
    CONTENT_MARK,
    COURSE_ROW,
    GRADE_KEY_PREFIX,
    GRADE_ONLY_LINE,
    MANUAL_NOTE,
    RELATIVE_TIME_RE,
    check_key,
    content_marker,
    escape_markdown,
    former_notice_titles,
)
from bb_sync.core.due_history_content import PendingContent, parse_pending_content
from bb_sync.core.due_history_notices import (
    PendingNotice,
    missing_announcements,
    parse_pending_announcements,
)
from bb_sync.core.due_history_todos import PendingTodos, parse_pending_todos
from bb_sync.core.due_identity import EVENT_KINDS, task_title
from bb_sync.core.errors import BbSyncError


def read_previous(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        raise BbSyncError(f"无法读取原待办，未写入 {path}（{exc}）") from exc


def pending_content_details(path: Path) -> dict[str, dict[str, PendingContent]]:
    return parse_pending_content(read_previous(path))


def pending_content_by_course(path: Path) -> dict[str, set[str]]:
    return {course: set(items) for course, items in pending_content_details(path).items()}


def pending_todos(path: Path) -> dict[str, PendingTodos]:
    return parse_pending_todos(read_previous(path), date.today())


def pending_announcements(path: Path) -> dict[str, list[PendingNotice]]:
    return parse_pending_announcements(read_previous(path), date.today())


def covers_pending(
    previous: str,
    items: list[DueItem],
    today: date | None,
    event_changes: Mapping[str, Collection[EventChange]] | None,
) -> bool:
    """落盘前按最新文件复核。已勾选的撤下任务可正常退出清单。"""
    current = {(t.course_id, t.content_id): t for t in items if t.content_id}
    for course, pending in parse_pending_content(previous).items():
        for content_id, old in pending.items():
            item = current.get((course, content_id))
            if item is None or old.reduced(item, merged=True):
                return False
    day = today or date.today()
    for course, todos in parse_pending_todos(previous, day).items():
        if todos.missing(course, items) or todos.missing_mixed(course, items):
            return False
    for course, expected in parse_pending_announcements(previous, day).items():
        if missing_announcements(course, expected, items, (event_changes or {}).get(course, ())):
            return False
    return True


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


def manual_content(previous: str) -> str:
    """取出上一版 due.md 里生成区之外、需要原样保留的内容。"""
    if not previous.strip():
        return ""
    begin = previous.find(BLOCK_BEGIN)
    end = previous.find(BLOCK_END)
    if begin != -1 and end > begin:
        before = previous[:begin].rstrip()
        after = previous[end + len(BLOCK_END) :].strip()
        manual = f"{before}\n\n{after}".strip()
    else:
        manual = _legacy_manual_content(previous)
    manual = manual.replace(MANUAL_NOTE, "").strip()
    return manual


def covers_previous(previous: str, course_ids: set[str]) -> bool:
    """新文件记录包括空课程在内的 ID。旧文件从摘要和生成行恢复可核对的范围。"""
    _, begin, rest = previous.partition(BLOCK_BEGIN)
    managed = rest.partition(BLOCK_END)[0] if begin else previous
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


_COURSE_CODE_RE = re.compile(r"\b[A-Z]{3,4}\d{4}[A-Z]?\b")


@dataclass(frozen=True)
class _SavedTask:
    key: str  # 内容标记或含链接、日期、类型的完整签名。手写行为空。
    course_id: str
    code: str
    title: str
    day: str
    checked: bool
    event: bool = False

    @property
    def grade_only(self) -> bool:
        return self.key.startswith(GRADE_KEY_PREFIX)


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
        "", "", codes[0], task_title(title), dates[0] if len(dates) == 1 else "", True
    )


def _saved_checks(markdown: str) -> tuple[list[_SavedTask], set[str], set[str]]:
    """恢复生成区的任务、交付步骤和未解决的归属提示。手写区不能伪造生成区勾选。"""
    rows: list[_SavedTask] = []
    steps: set[str] = set()
    pending: set[str] = set()
    before, begin, tail = markdown.partition(BLOCK_BEGIN)
    block, end, after = tail.partition(BLOCK_END)
    managed = block if begin and end else markdown
    manual = before + "\n" + after if begin and end else markdown
    for line in manual.splitlines():
        if (
            (match := CHECKBOX_LINE_RE.match(line))
            and match["mark"].lower() == "x"
            and (task := _manual_task(match["body"]))
        ):
            rows.append(task)
    active = ""
    lines = managed.splitlines()
    for index, line in enumerate(lines):
        if active and line.startswith("  - "):
            if line.startswith("  - **待核对**") and CHECK_REVIEW in line:
                pending.add(active)
            if (
                CONTENT_MARK.fullmatch(active)
                and (step := CHECKBOX_LINE_RE.match(line[2:]))
                and step["mark"].lower() == "x"
            ):
                steps.add(f"{active} {step['body']}")
            continue
        active = ""
        match = CHECKBOX_LINE_RE.match(line)
        if not match:
            continue
        body = match["body"].rstrip()
        tag = CONTENT_MARK.search(body)
        if tag:
            body = body[: tag.start()].rstrip()
        signature = ALIAS_NOTE_RE.sub("", RELATIVE_TIME_RE.sub("", body, count=1))
        row = COURSE_ROW.fullmatch(signature)
        if not row or (tag and tag[1] != row["id"]):
            continue
        active = tag[0] if tag else signature
        if not tag and index + 1 < len(lines) and lines[index + 1].rstrip() == GRADE_ONLY_LINE:
            active = GRADE_KEY_PREFIX + signature
        rows.append(
            _SavedTask(
                active,
                row["id"],
                row["course"],
                task_title(row["title"]),
                row["day"],
                match["mark"].lower() == "x",
                row["badge"] in ("【测验】", "【考试】"),
            )
        )
    return rows, steps, pending


def _can_migrate_check(row: _SavedTask, item: DueItem, course_ids: set[str]) -> bool:
    """仅迁移能核对日期的旧勾选。已带内容 ID 的任务只认原 ID。"""
    if row.grade_only or CONTENT_MARK.fullmatch(row.key) or item.date_conflict:
        return False
    try:
        day = date.fromisoformat(row.day)
    except ValueError:
        return False
    if item.due_date != day and not (
        not item.due_date and item.due_window and item.due_window[0] <= day <= item.due_window[1]
    ):
        return False
    # 评分行按名字匹配，不能独自证明新入口就是旧 To Do。
    if "grades" in item.sources and not any(
        e.source != "grades" and e.day == day for e in dates_for(item)
    ):
        return False
    if row.course_id:
        return row.course_id == item.course_id and bool(content_marker(item))
    # 兼容有日期的手写记录，仅限课程唯一的普通 To Do。
    return (
        course_ids == {item.course_id}
        and not item.content_id
        and item.kind == "task"
        and (not item.sources or item.sources == ("todo",))
    )


def _split_successors(row: _SavedTask, items: list[DueItem], old_keys: Counter[str]) -> set[str]:
    """旧勾选无法证明多阶段任务的任一交付物已完成，需逐项提示复核。"""
    if (
        not row.course_id
        or ("project" not in row.title and not row.title.startswith("未命名提交 · "))
        or row.grade_only
        or CONTENT_MARK.fullmatch(row.key)
    ):
        return set()
    return {
        check_key(task)
        for task in items
        if task.course_id == row.course_id
        and "announcement" in task.sources
        and task.kind not in EVENT_KINDS
        and row.title in former_notice_titles(task)
        and check_key(task) not in old_keys
    }


def restore_checks(courses: list[Course], items: list[DueItem], previous: str) -> set[str]:
    """先认回唯一身份，再尝试一次旧格式迁移。歧义保留在条目上，供预览、JSON 和清单共用。"""
    rows, done, pending = _saved_checks(previous)
    old_keys = Counter(row.key for row in rows if row.key)
    keys = Counter(check_key(t) for t in items)
    courses_by_code: dict[str, set[str]] = defaultdict(set)
    for course in courses:
        courses_by_code[course.code].add(course.bb_id)
    candidates: dict[tuple[str, str], list[DueItem]] = defaultdict(list)
    for item in items:
        candidates[item.course_code, task_title(escape_markdown(item.title))].append(item)
    old_titles = Counter(
        (r.course_id, r.code, r.title) for r in rows if not r.event and not r.grade_only
    )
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
        pending.update(_split_successors(row, items, old_keys))
        matches = candidates[row.code, row.title]
        same = [t for t in matches if row.course_id == t.course_id] if row.course_id else matches
        tasks = [t for t in same if t.sources != ("grades",)]
        for item in tasks or same or matches:
            key = check_key(item)
            if key in old_keys or item.kind in EVENT_KINDS:
                # 用户明确取消的勾选优先于手写区和其他历史条目。
                continue
            if (
                len(tasks) == 1
                and old_titles[row.course_id, row.code, row.title] == 1
                and _can_migrate_check(row, item, courses_by_code[row.code])
            ):
                done.add(key)
            else:
                pending.add(key)
    for i, item in enumerate(items):
        key = check_key(item)
        reasons = tuple(r for r in item.review_reasons if r != CHECK_REVIEW)
        if key in pending and key not in done:
            reasons += (CHECK_REVIEW,)
        if reasons != item.review_reasons:
            items[i] = replace(item, review_reasons=reasons)
    return done
