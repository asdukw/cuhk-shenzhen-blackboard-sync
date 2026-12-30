"""多来源作业的缺失、冲突、迁移与写前复核。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.deadlines import read_grade_deadlines
from bb_sync.blackboard.models import DeadlineEvidence, DueFileStatus
from bb_sync.core import due, service
from bb_sync.core.deadline_time import resolve_deadline
from bb_sync.core.due import (
    merge_due_items,
    merge_grade_deadlines,
    update_due_markdown,
    write_due_markdown,
)
from conftest import file_snapshot, sample_task
from due_protection_helpers import (
    COURSES,
    DAY,
    ENTRY,
    FIRST,
    OLD,
    SECOND,
    _assignment_notice,
    _checked,
    _mark,
)
from due_protection_helpers import recheck_scan as recheck_scan

# 没有内容 ID 的多来源作业


@pytest.fixture(params=["due", "run"])
def mixed_scan(request, cli, courses, previous, monkeypatch, fixed_scan_day):
    """第一门课按来源提供截止日，另一门课始终保留已勾选的期末论文。"""
    course, other = courses
    command = request.param

    def scan(status, **days):
        def todos(page, c, console):
            if c == other:
                return [sample_task(c, "期末论文")]
            if "todo" not in days:
                return []
            row = {"title": "Assignment 1", "due_text": f"Due 12/{days['todo']}/2098 22:00"}
            return scraper.parse_due_entries([row], c)

        notices = []
        if "announcement" in days:
            notices.append(_assignment_notice(course, day=days["announcement"], clock=" at 22:00"))
        grades = []
        if "grades" in days:
            day = days["grades"]
            stamp = DeadlineEvidence("grades", date(2098, 12, day), f"Due 12/{day}/2098")
            grades.append(("Assignment 1", stamp))
        monkeypatch.setattr(scraper, "scrape_due_items", todos)
        monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda page: notices)
        monkeypatch.setattr(
            service.deadlines, "read_grade_deadlines", lambda p, c: grades if c == course else []
        )
        before = file_snapshot(previous)
        result = cli(["--json", command, "--root", str(previous.parent)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        items = data["items" if command == "due" else "due_items"]
        titles = sorted(i["title"] for i in items)
        assert titles == (["Assignment 1", "期末论文"] if days else ["期末论文"])
        conflict = len(set(days.values())) > 1
        assert data["date_conflicts"] == int(conflict)
        if days:
            [item] = [i for i in items if i["course_id"] == course.bb_id]
            assert not item["content_id"] and item["date_conflict"] is conflict
            assert set(item["sources"]) == set(days)
            assert {(e["source"], e["date"]) for e in item["deadline_evidence"]} == {
                (source, f"2098-12-{day}") for source, day in days.items()
            }
        assert data["due_file_status"] == status
        assert data["due_complete"] is (status != "skipped_incomplete")
        if status != "written":
            assert file_snapshot(previous) == before
        if status == "skipped_incomplete":
            assert "未写入" in result.stderr and "Congratulations" not in result.stderr
        assert "期末论文" in _checked(previous)[0]
        text = previous.read_text(encoding="utf-8")
        assert "保留纸质版" in text
        if days and status == "written":
            assert any(s.startswith("- [ ] **") and "Assignment 1" in s for s in text.splitlines())

    return scan


@pytest.mark.parametrize(
    ("left", "right", "day", "remaining"),
    [
        ("todo", "announcement", 26, None),
        ("todo", "grades", 27, None),
        ("announcement", "grades", 26, None),
        ("todo", "announcement", 27, "todo"),
        ("todo", "announcement", 27, "announcement"),
        ("todo", "grades", 27, "todo"),
        ("todo", "grades", 27, "grades"),
        ("announcement", "grades", 27, "announcement"),
        ("announcement", "grades", 27, "grades"),
    ],
)
def test_pending_mixed_sources_disappear(mixed_scan, left, right, day, remaining):
    """两边日期相同也不能整项消失。曾有冲突时，只剩任意一方均不足以解除冲突。"""
    original = {left: 26, right: day}
    mixed_scan("written", **original)
    preview = {remaining: original[remaining]} if remaining else {}
    mixed_scan("skipped_incomplete", **preview)


@pytest.mark.parametrize(
    ("left", "right"), [("todo", "announcement"), ("todo", "grades"), ("announcement", "grades")]
)
def test_mixed_conflict_resolved_or_checked(mixed_scan, previous, left, right):
    """两边仍在时可重复同步、确认改期。用户勾选后允许撤下。"""
    conflict = {left: 26, right: 27}
    mixed_scan("written", **conflict)
    mixed_scan("unchanged", **conflict)
    resolved = {left: 27, right: 27}
    mixed_scan("written", **resolved)
    mixed_scan("unchanged", **resolved)
    text = previous.read_text(encoding="utf-8")
    assert "截止时间冲突" not in text and "- [ ] **2098-12-27" in text
    previous.write_text(text.replace("- [ ] **", "- [x] **"), encoding="utf-8")
    mixed_scan("written")
    assert "Assignment 1" not in previous.read_text(encoding="utf-8")


def test_mixed_conflict_rechecks_only_missing_page(recheck_scan, courses, monkeypatch):
    """同一条作业先后遇到主页、成绩页漏项，只复查当轮缺项的课程和页面。"""
    invoke, path, _ = recheck_scan
    course, other = courses
    todo = scraper.parse_due_entries(
        [{"title": "Assignment 1", "due_text": "Due 12/26/2098"}], course
    )
    grade = DeadlineEvidence("grades", date(2098, 12, 27), "Due 12/27/2098")

    def scan(missing=None):
        calls = {"todo": [], "grades": []}

        def read(source, c):
            calls[source].append(c)
            if c != course or (source == missing and calls[source].count(course) == 1):
                return []
            return todo if source == "todo" else [(course.code + "_Assignment 1", grade)]

        monkeypatch.setattr(scraper, "scrape_due_items", lambda p, c, console: read("todo", c))
        monkeypatch.setattr(
            service.deadlines, "read_grade_deadlines", lambda p, c: read("grades", c)
        )
        data, items = invoke([])
        for source, reads in calls.items():
            assert reads.count(course) == 1 + int(source == missing) and reads.count(other) == 1
        assert [r["page_retries"] for r in data["due_coverage"]] == [int(bool(missing)), 0]
        assert data["due_complete"] and data["date_conflicts"] == 1
        [item] = items
        assert set(item["sources"]) == {"todo", "grades"}
        return data["due_file_status"]

    assert scan() == "written"
    before = file_snapshot(path)
    for missing in ("todo", "grades", None):
        assert scan(missing) == "unchanged"
        assert file_snapshot(path) == before


def test_mixed_conflict_rechecks_announcement_before_writing(recheck_scan, courses, monkeypatch):
    """同课的另一条公告不能替代旧日期，也不能覆盖仍有冲突的公告原文。"""
    invoke, path, command = recheck_scan
    course = courses[0]
    grade = DeadlineEvidence("grades", date(2098, 12, 26), "Due 12/26/2098")
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: [("Assignment 1", grade)] if c == course else [],
    )
    old, other = _assignment_notice(course), _assignment_notice(course, 2)
    data, original = invoke([old])
    assert data["due_complete"] and data["date_conflicts"] == 1
    before = file_snapshot(path)
    raw = path.parent / course.slug / "announcements.md"
    saved = file_snapshot(raw) if command == "run" else None
    data, items = invoke([other], [other])
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert not data["due_coverage"][0]["announcement_ok"]
    assert {i["title"] for i in items} == {"Assignment 1", "Assignment 2"}
    assert file_snapshot(path) == before
    if command == "run":
        assert file_snapshot(raw) == saved

    data, items = invoke([], [old])
    assert data["due_complete"] and data["due_file_status"] == "unchanged"
    assert [r["announcement_rechecks"] for r in data["due_coverage"]] == [1, 0]
    assert items == original and file_snapshot(path) == before
    assert invoke([old])[0]["due_file_status"] == "unchanged"


def test_mixed_three_sources_guard_stays_at_write_time(tmp_path):
    """直接写入和预演都要核对旧文件，不能分散到不同任务或用同名记录抵扣。"""
    path = tmp_path / "due.md"
    notice = DeadlineEvidence("announcement", DAY, "Deadline 17:00", "17:00")
    grade = DeadlineEvidence("grades", DAY.replace(day=25), "Due Oct 25, 2026")
    task = resolve_deadline(OLD, notice, grade)
    assert task.date_conflict and write_due_markdown(path, COURSES, [task], today=DAY)
    before = file_snapshot(path)
    two = resolve_deadline(OLD, grade)
    for preview in (
        [two],
        [two, replace(task, course_id=SECOND.bb_id)],
        [two, replace(task, kind="exam")],
        [two, replace(ENTRY, sources=("announcement",), deadline_evidence=(notice,))],
        [resolve_deadline(OLD, replace(notice, time=""), grade)],
        [resolve_deadline(OLD, notice), replace(OLD, sources=("grades",))],
    ):
        for dry_run in (False, True):
            status = update_due_markdown(path, COURSES, preview, dry_run=dry_run, today=DAY)
            assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    revised = resolve_deadline(OLD, notice, replace(grade, day=DAY))
    assert write_due_markdown(path, COURSES, [revised], today=DAY)


def test_mixed_unique_migration_cannot_reuse_an_existing_content_id(tmp_path):
    path = tmp_path / "due.md"
    notice = DeadlineEvidence("announcement", DAY, "Deadline today")
    task = resolve_deadline(OLD, notice)
    other = replace(ENTRY, content_id="_12_1")
    rows = [task, ENTRY, other]
    assert write_due_markdown(path, COURSES, rows, today=DAY)
    assert update_due_markdown(path, COURSES, rows, today=DAY) == DueFileStatus.UNCHANGED
    _mark(path, 1)
    _mark(path, 2)
    before = file_snapshot(path)
    assert (
        update_due_markdown(path, COURSES, [ENTRY], today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE
    )
    assert file_snapshot(path) == before
    new = replace(ENTRY, content_id="_13_1", title="HW #01", due_date=DAY.replace(day=27))
    assert write_due_markdown(path, COURSES, [new], today=DAY)


def test_mixed_todo_date_not_lent_by_grades(tmp_path):
    path = tmp_path / "due.md"
    grade = DeadlineEvidence("grades", DAY, "Due Oct 24, 2026")
    known = resolve_deadline(OLD, grade)
    tbd = scraper.parse_due_entries([{"title": OLD.title, "due_text": "Due TBD"}], FIRST)[0]
    borrowed = resolve_deadline(tbd, grade)
    assert write_due_markdown(path, COURSES, [known], today=DAY)
    assert (
        update_due_markdown(path, COURSES, [borrowed], today=DAY)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )
    # 若此前公告明确了日期，无法只靠成绩页抵扣。
    notice = DeadlineEvidence("announcement", DAY, "Deadline today")
    assert write_due_markdown(path, COURSES, [resolve_deadline(borrowed, notice)], today=DAY)
    assert (
        update_due_markdown(path, COURSES, [borrowed], today=DAY)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )
    # 上次原本就是待定，成绩页补出同一个日期，可以原样重跑。
    fresh = tmp_path / "new.md"
    assert write_due_markdown(fresh, COURSES, [borrowed], today=DAY)
    assert update_due_markdown(fresh, COURSES, [borrowed], today=DAY) == DueFileStatus.UNCHANGED


@pytest.mark.parametrize(
    ("todo", "postponed"), [(None, True), ("", False), ("", True), ("Due TBD", True)]
)
def test_mixed_originally_undated_sources_can_repeat(tmp_path, todo, postponed):
    """公告明确延期、To Do 原本没有日期时，成绩页唯一的日期不触发误拦。"""
    path = tmp_path / "due.md"
    tasks = (
        []
        if todo is None
        else scraper.parse_due_entries([{"title": "Assignment 1", "due_text": todo}], FIRST)
    )
    notices = (
        scraper.parse_announcement_due_items(
            [
                {
                    "title": "Assignment 1",
                    "body_markdown": "Assignment 1 deadline postponed until further notice.",
                }
            ],
            FIRST,
            today=DAY,
        )
        if postponed
        else []
    )
    grade = DeadlineEvidence("grades", DAY, "Due 10/24/2026 19:00", "19:00")
    rows = [("Assignment 1", grade)]
    items = merge_grade_deadlines(FIRST, merge_due_items(tasks, notices), rows)
    [item] = items
    assert item.due_date == DAY and item.due_time == "19:00"
    assert item.needs_review and ("announcement" in item.sources) == postponed
    assert write_due_markdown(path, COURSES, items, today=DAY)
    old = due.pending_todos(path)[FIRST.bb_id]
    assert not old.recheck_source("todo", tasks)
    assert not old.recheck_source("announcement", notices)
    assert not old.recheck_grades(FIRST, rows)
    assert update_due_markdown(path, COURSES, items, today=DAY) == DueFileStatus.UNCHANGED
    grade_only = merge_grade_deadlines(FIRST, [], rows)
    assert (
        update_due_markdown(path, COURSES, grade_only, today=DAY)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )


def test_mixed_clock_loss_and_valid_move_preserve_the_right_files(
    recheck_scan, courses, monkeypatch
):
    invoke, path, command = recheck_scan
    course = courses[0]

    def set_time(clock):
        rows = [{"title": "Assignment 1", "due_text": f"Due 12/27/2098{clock}"}]
        tasks = scraper.parse_due_entries(rows, course)
        monkeypatch.setattr(
            scraper, "scrape_due_items", lambda p, c, console: tasks if c == course else []
        )

    full = _assignment_notice(course, clock=" at 17:00")
    partial = _assignment_notice(course)
    another = _assignment_notice(course, 2)
    set_time("")
    assert invoke([full])[0]["due_complete"]
    raw = path.parent / course.slug / "announcements.md"
    saved = file_snapshot(raw) if command == "run" else None
    before = file_snapshot(path)
    data, _ = invoke([partial], [partial])
    assert not data["due_complete"] and file_snapshot(path) == before
    if command == "run":
        assert file_snapshot(raw) == saved
    assert invoke([partial], [full])[0]["due_file_status"] == "unchanged"
    # 同一作业改由 To Do 单独提供相同的精确日期，允许迁移，另一条公告正常写入。
    set_time(" 17:00")
    data, items = invoke([another], [another])
    assert data["due_complete"] and len(items) == 2
    if command == "run":
        assert another["title"] in raw.read_text(encoding="utf-8")


@pytest.mark.parametrize("retry", ["timeout", "lost_new_row"])
def test_mixed_grade_retry_preserves_first_preview(recheck_scan, courses, monkeypatch, retry):
    """首读只有新行，复查超时或只找回旧行时，保留首读预览和旧清单。"""
    invoke, path, _ = recheck_scan
    course = courses[0]
    notice = _assignment_notice(course, day=26)
    old = [["Assignment 1", "Due: December 27, 2098"]]
    new = [["Assignment 2", "Due: December 28, 2098 17:00"]]
    page = Mock()

    def visit(url, **kwargs):
        page.url = url
        if page.goto.call_count == 3 and retry == "timeout":
            raise TimeoutError("复查超时")
        page.evaluate.return_value = new if page.goto.call_count == 2 else old

    page.goto.side_effect = visit
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: read_grade_deadlines(page, c) if c == course else [],
    )
    data, _ = invoke([notice])
    assert data["due_complete"] and data["date_conflicts"] == 1 and page.goto.call_count == 1
    before = file_snapshot(path)
    data, items = invoke([notice])
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    row, other = data["due_coverage"]
    assert page.goto.call_count == 3 and row["page_retries"] == 1 and not other["page_retries"]
    assert not row["grades_ok"] and row["grade_dates"] == 1 and data["grades_failed"] == 1
    assert [(i["title"], i["sources"], i["due_date"], i["due_time"]) for i in items] == [
        ("Assignment 1", ["announcement"], "2098-12-26", None),
        ("Assignment 2", ["grades"], "2098-12-28", "17:00"),
    ]
    assert file_snapshot(path) == before


def test_mixed_protection_survives_adoption(mixed_scan):
    """纯 To Do 吸收公告后，下一轮仍须保护同一条旧任务。"""
    mixed_scan("written", todo=26)
    mixed_scan("written", todo=26, announcement=27)
    mixed_scan("skipped_incomplete")
