"""全局公告的读取与逐课复查。只用覆盖完整的同一版公告替换首读结果。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import Page

from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import Course, DueItem, EventChange
from bb_sync.blackboard.retry import PAGE_READ_ERRORS, PageReader
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import due
from bb_sync.core.due_history_notices import PendingNotice
from bb_sync.core.errors import NetworkError
from bb_sync.core.output import Console

NoticeGroups = dict[str, list[dict[str, str]]]


def load_announcements(
    page: Page,
    courses: list[Course],
    console: Console,
    ambiguous: dict[str, list[str]] | None = None,
    *,
    recheck: bool = False,
) -> NoticeGroups | None:
    """一次抓取全部公告并按课程分发；返回 None 表示抓取失败（所有课程公告缺失）。"""
    try:
        if recheck:
            # 此处已经是因旧公告缺失而进行的额外复查，不在复查内再次重试。
            entries = scraper.scrape_announcement_entries(page)
        else:
            reader = PageReader(page)
            entries = reader.read(scraper.scrape_announcement_entries)
            if reader.retries:
                console.log("[due] 公告页重试成功")
        return scraper.group_announcement_entries(entries, courses, ambiguous=ambiguous)
    except PAGE_READ_ERRORS as exc:  # 公告失败不阻塞主流程
        if is_target_closed(exc):
            raise
        console.warn(f"公告抓取失败（全部课程）: {exc}")
        return None


@dataclass
class NoticeCheck:
    """复用每门课的公告解析结果。仅未完成任务缺失时追加复查。"""

    items: list[DueItem] = field(default_factory=list)
    error: str = ""
    rechecks: int = 0
    changes: list[EventChange] = field(default_factory=list)


def check_announcements(
    page: Page,
    courses: list[Course],
    console: Console,
    groups: NoticeGroups | None,
    ambiguous: dict[str, list[str]],
    path: Path,
    pending: dict[str, due.PendingTodos],
) -> dict[str, NoticeCheck]:
    """全局页只补读一次。只替换复核通过的整门课，禁止拼接两个版本的公告。"""
    if not groups:
        return {}
    expected = due.pending_announcements(path)
    checks, missing = _initial_checks(courses, groups, ambiguous, expected, pending)
    if not missing:
        return checks

    console.log(f"[due] {len(missing)} 门课缺少上次的公告任务，复查全局公告页")
    uncertain: dict[str, list[str]] = {}
    fresh = load_announcements(page, courses, console, uncertain, recheck=True)
    for course in courses:
        cid = course.bb_id
        if cid not in checks:
            continue
        check = checks[cid]
        if cid not in missing:
            # 复查拿到的是全局页。另一门课若有新增或更改，也须整课验证，不能只看触发者。
            # 未返回该课任何公告时，沿用该课已验证的首读，不能用空快照撤下它。
            if check.error or not fresh or cid not in fresh:
                continue
            if not fresh[cid] and groups[cid]:
                continue
            if cid not in uncertain and fresh[cid] == groups[cid]:
                continue
        check.rechecks = 1
        if not fresh or cid not in fresh:
            check.error = check.error or "复查时未取得本课程公告，请核对"
            continue
        if cid in uncertain:
            ambiguous[cid] = uncertain[cid]
            continue
        _apply_revision(course, groups, fresh[cid], expected.get(cid, []), check)
    return checks


def _initial_checks(
    courses: list[Course],
    groups: NoticeGroups,
    ambiguous: dict[str, list[str]],
    expected: dict[str, list[PendingNotice]],
    pending: dict[str, due.PendingTodos],
) -> tuple[dict[str, NoticeCheck], set[str]]:
    """分别记录各课的首读结果和需要复查的课程 ID。"""
    checks: dict[str, NoticeCheck] = {}
    missing: set[str] = set()
    for course in courses:
        cid = course.bb_id
        if cid in ambiguous or cid not in groups:
            continue
        check = checks[cid] = NoticeCheck()
        try:
            check.items = scraper.parse_announcement_due_items(
                groups[cid], course, changes=check.changes
            )
        except NetworkError as exc:
            check.changes.clear()
            check.error = f"公告解析失败（{type(exc).__name__}）"
            continue
        # 混合任务可迁移，须等其他来源到齐才能下结论。此前不能让缺项公告覆盖旧文件。
        if cid in pending and pending[cid].recheck_source("announcement", check.items):
            missing.add(cid)
        if cid not in expected:
            continue
        if lost := due.missing_announcements(cid, expected[cid], check.items, check.changes):
            check.error = "未勾选的公告任务缺失或截止时刻不完整，请核对：" + "、".join(
                title for _, title in lost
            )
            missing.add(cid)
    return checks, missing


def _apply_revision(
    course: Course,
    groups: NoticeGroups,
    entries: list[dict[str, str]],
    expected: list[PendingNotice],
    check: NoticeCheck,
) -> None:
    """同时核对首读和历史证据，通过后再一起替换原文、待办和场次变更。"""
    cid = course.bb_id
    try:
        revised_changes: list[EventChange] = []
        revised = scraper.parse_announcement_due_items(entries, course, changes=revised_changes)
    except NetworkError as exc:
        check.error = f"复查公告解析失败（{type(exc).__name__}）"
        return
    reduced = Counter(scraper.announcement_keys(groups[cid])) - Counter(
        scraper.announcement_keys(entries)
    )
    if reduced or due.missing_announcements(
        cid, due.observed_notices(check.items), revised, revised_changes
    ):
        check.error = "复查时部分公告、正文或截止时刻消失，请核对"
    elif due.missing_announcements(cid, expected, revised, revised_changes):
        check.error = check.error or "复查的公告仍不能核实旧清单，请核对"
    else:
        groups[cid] = entries
        check.items = revised
        check.changes = revised_changes
        check.error = ""


def course_notices(
    course: Course,
    console: Console,
    announcements: NoticeGroups | None,
    check: NoticeCheck | None,
    uncertain: tuple[str, ...],
) -> tuple[list[DueItem], bool]:
    """优先复用全局公告复核结果，区分本课空分组和公告源不可用。"""
    label = course.code or course.title
    if check is not None:
        if check.error:
            console.warn(f"[due] {label} {check.error}")
        return check.items, not check.error and not uncertain
    if announcements is None:
        return [], False
    if course.bb_id not in announcements:
        console.warn(f"[due] {label} 公告解析失败: 缺少本课程的公告分组")
        return [], False
    entries = announcements[course.bb_id]
    try:
        return scraper.parse_announcement_due_items(entries, course), not uncertain
    except NetworkError as exc:
        console.warn(f"[due] {label} 公告解析失败: {exc}")
        return [], False
