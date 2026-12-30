"""未完成的 To Do 消失、改期或迁移时核对原有证据。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import DeadlineEvidence, DueFileStatus
from bb_sync.core import service
from bb_sync.core.deadline_time import resolve_deadline
from bb_sync.core.due import build_due_markdown, update_due_markdown, write_due_markdown
from conftest import file_snapshot, raise_timeout
from due_protection_helpers import COURSES, DAY, ENTRY, FIRST, OLD, SECOND, _checked, _mark

# 未勾选的纯 To Do


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("outcome", ["missing", "empty", "recovered", "undated", "timeout"])
def test_missing_todo_rechecks_one_course(cli, command, outcome, courses, tmp_path, monkeypatch):
    path = tmp_path / "due.md"
    course = courses[0]
    first, second = scraper.parse_due_entries(
        [{"title": f"HW {n}", "due_text": "Due 04/15/2098"} for n in (1, 2)], course
    )
    path.write_text("手写笔记\n", encoding="utf-8")
    write_due_markdown(path, courses, [first, second])
    _mark(path)
    before = file_snapshot(path)
    calls = []

    def read(page, c, console):
        calls.append(c.bb_id)
        if c != course or outcome == "empty":
            return []
        if outcome == "undated":
            return [first, replace(second, due_date=None, due_text="TBD", deadline_evidence=())]
        if calls.count(c.bb_id) == 2:
            if outcome == "timeout":
                raise_timeout()
            if outcome == "recovered":
                return [first, second]
        return [first]

    monkeypatch.setattr(scraper, "scrape_due_items", read)
    args = ["--json", command, "--root", str(tmp_path)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    row, other = data["due_coverage"]
    assert calls == [course.bb_id, course.bb_id, courses[1].bb_id]
    assert row["page_retries"] == 1 and other["page_retries"] == 0 and other["todo_ok"]
    assert file_snapshot(path) == before and "Congratulations" not in result.stderr
    if outcome == "recovered":
        assert data["due_complete"] and data["due_file_status"] == "unchanged"
        assert row["todo_ok"] and not row["todo_error"]
        return
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert not row["todo_ok"] and row["todo_error"]
    if command == "due":
        assert data["failed"] == 1
    if outcome != "timeout":
        assert "HW 2" in row["todo_error"] and "旧清单" in result.stderr
    preview = data["items" if command == "due" else "due_items"]
    assert len(preview) == {"empty": 0, "undated": 2}.get(outcome, 1)
    # 确认已撤下时可自行勾选，下一次同步不再冻结。
    _mark(path, 1)
    calls.clear()
    assert cli(args).json()["due_complete"]
    assert calls == [c.bb_id for c in courses] and "手写笔记" in path.read_text(encoding="utf-8")


def test_todo_rechecks_managed_scope_and_duplicate_counts(tmp_path):
    path = tmp_path / "due.md"
    same = replace(OLD, due_date=DAY.replace(day=25))
    assert write_due_markdown(path, COURSES, [OLD, same], today=DAY)
    before = file_snapshot(path)
    assert update_due_markdown(path, COURSES, [OLD], today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE
    assert file_snapshot(path) == before
    _mark(path)
    before = file_snapshot(path)
    for item in (
        OLD,
        replace(same, course_id=SECOND.bb_id),
        replace(same, kind="quiz", sources=("announcement",)),
        replace(same, sources=("grades",)),
        replace(same, title="Assignment 1-2"),
    ):
        status = update_due_markdown(path, COURSES, [item], today=DAY, dry_run=True)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [same], today=DAY)
    assert not _checked(path)
    assert write_due_markdown(path, COURSES, [], today=DAY.replace(day=26))


@pytest.mark.parametrize(
    "target", [ENTRY, replace(ENTRY, content_id="", sources=("announcement",)), OLD]
)
def test_todo_allows_unique_migration_and_reschedule(tmp_path, target):
    path = tmp_path / "due.md"
    assert write_due_markdown(path, COURSES, [OLD], today=DAY)
    revised = replace(target, title="HW #01", due_date=DAY.replace(day=26))
    assert write_due_markdown(path, COURSES, [revised], today=DAY)
    assert not _checked(path)


@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize(
    "target", [ENTRY, replace(ENTRY, content_id="", sources=("announcement",))]
)
def test_todo_migration_cannot_reuse_checked_or_past_row(tmp_path, target, checked):
    path = tmp_path / "due.md"
    later = DAY.replace(day=25)
    assert write_due_markdown(path, COURSES, [OLD, replace(OLD, due_date=later)], today=DAY)
    if checked:
        _mark(path)
    before = file_snapshot(path)
    today = DAY if checked else later
    status = update_due_markdown(path, COURSES, [target], today=today)
    assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [replace(target, due_date=later)], today=today)


@pytest.mark.parametrize(("old", "new"), [("23:59", ""), ("23:59:59", "23:59")])
def test_todo_clock_precision_survives_same_day_refresh(tmp_path, old, new):
    path = tmp_path / "due.md"

    def task(clock):
        return scraper.parse_due_entries(
            [{"title": OLD.title, "due_text": f"Due 10/24/2026 {clock}"}], FIRST
        )[0]

    assert write_due_markdown(path, COURSES, [task(old)], today=DAY)
    before = file_snapshot(path)
    # 成绩页补足了同一时刻，也不能据此判定 To Do 本身已读全。
    grade = DeadlineEvidence("grades", DAY, f"10/24/2026 {old}", old)
    for item in (task(new), resolve_deadline(task(new), grade), ENTRY):
        status = update_due_markdown(path, COURSES, [item], today=DAY)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [task("17:00:00")], today=DAY)
    assert write_due_markdown(
        path, COURSES, [replace(OLD, due_date=DAY.replace(day=25))], today=DAY
    )


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("retired", ["checked", "past"])
def test_grade_date_cannot_replace_missing_todo(
    cli, command, retired, courses, tmp_path, monkeypatch
):
    """仅剩日期待定的同名行。成绩页补出的显示日期不能证明原 To Do 还在。"""
    courses[:] = courses[:1]
    [course] = courses
    pending, unknown, past = scraper.parse_due_entries(
        [{"title": "Lab", "due_text": t} for t in ("Due 04/25/2098", "Due TBD", "Due 04/15/2020")],
        course,
    )
    path = tmp_path / "due.md"
    assert write_due_markdown(path, courses, [pending, unknown if retired == "checked" else past])
    if retired == "checked":
        _mark(path, 1)
        assert "日期未知" in _checked(path)[0]
    before = file_snapshot(path)
    grade = DeadlineEvidence("grades", pending.due_date, pending.due_text)
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [("Lab", grade)])
    monkeypatch.setattr(scraper, "scrape_due_items", lambda *a: [unknown])
    args = ["--json", command, "--root", str(tmp_path)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [row] = data["due_coverage"]
    [preview] = data["items" if command == "due" else "due_items"]
    assert preview["sources"] == ["todo", "grades"] and preview["due_date"] == "2098-04-25"
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert row["page_retries"] == 1 and not row["todo_ok"] and "Lab" in row["todo_error"]
    assert file_snapshot(path) == before
    # To Do 本身提供同一个日期，允许正常更新。
    monkeypatch.setattr(scraper, "scrape_due_items", lambda *a: [pending])
    assert cli(args).json()["due_complete"] and not _checked(path)


@pytest.mark.parametrize("clock", ["", "23:59:59"])
def test_todo_migration_requires_exact_day_not_window_start(tmp_path, clock):
    path = tmp_path / "due.md"
    task = replace(OLD, due_date=DAY.replace(day=26), due_time=clock)
    window = replace(ENTRY, due_date=None, due_window=(DAY.replace(day=25), DAY.replace(day=28)))
    assert write_due_markdown(path, COURSES, [task], today=DAY)
    before = file_snapshot(path)
    status = update_due_markdown(path, COURSES, [window], today=DAY)
    assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    precise = replace(window, due_date=task.due_date, due_time=clock)
    assert write_due_markdown(path, COURSES, [precise], today=DAY)


@pytest.mark.parametrize("checked", ["Assignment 1", "HW 1"])
def test_todo_same_day_alias_cannot_borrow_checked_clock(tmp_path, checked):
    path = tmp_path / "due.md"
    tasks = scraper.parse_due_entries(
        [
            {"title": title, "due_text": "Due 10/24/2026 23:59:59"}
            for title in ("Assignment 1", "HW 1")
        ],
        FIRST,
    )
    assert write_due_markdown(path, COURSES, tasks, today=DAY)
    index = 0 if checked == "Assignment 1" else 1
    _mark(path, index)
    assert _checked(path)[0].endswith(checked)
    before = file_snapshot(path)
    done, pending = tasks[index], tasks[1 - index]
    truncated = replace(pending, due_time="", due_text="Due 10/24/2026", deadline_evidence=())
    for rows in ([done], [done, truncated], [truncated, done]):
        status = update_due_markdown(path, COURSES, rows, today=DAY)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [pending], today=DAY)
    assert not _checked(path) and pending.title in path.read_text(encoding="utf-8")


def test_todo_rescheduled_alias_preserves_the_pending_identity(tmp_path):
    path = tmp_path / "due.md"
    active = replace(OLD, title="HW 1", due_date=DAY.replace(day=26))
    assert write_due_markdown(path, COURSES, [OLD, active], today=DAY)
    _mark(path)
    before = file_snapshot(path)
    for changed in (active.due_date, DAY.replace(day=27)):
        status = update_due_markdown(path, COURSES, [replace(OLD, due_date=changed)], today=DAY)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [replace(active, due_date=DAY)], today=DAY)
    assert not _checked(path)


def test_todo_unknown_dates_remain_distinct(tmp_path):
    path = tmp_path / "due.md"
    items = scraper.parse_due_entries(
        [{"title": "Lab", "due_text": text} for text in ("Due TBD", "Due Pending")], FIRST
    )
    assert len(items) == 2 and write_due_markdown(path, COURSES, items, today=DAY)
    assert update_due_markdown(path, COURSES, items, today=DAY) == DueFileStatus.UNCHANGED
    assert (
        update_due_markdown(path, COURSES, items[:1], today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE
    )


def test_todo_history_checks_all_conflicting_clocks(tmp_path):
    path = tmp_path / "due.md"
    rows = [{"title": "Lab", "due_text": f"Due 10/24/2026 {t}"} for t in ("17:00", "18:00")]
    both = scraper.parse_due_entries(rows, FIRST)
    assert both[0].date_conflict and write_due_markdown(path, COURSES, both, today=DAY)
    assert update_due_markdown(path, COURSES, both, today=DAY) == DueFileStatus.UNCHANGED
    one = scraper.parse_due_entries(rows[:1], FIRST)
    assert update_due_markdown(path, COURSES, one, today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE


def test_migration_cannot_borrow_the_entire_grade_deadline(tmp_path):
    path = tmp_path / "due.md"
    assert write_due_markdown(path, COURSES, [OLD], today=DAY)
    grade = DeadlineEvidence("grades", DAY, "Due 10/24/2026")
    only_grade = resolve_deadline(replace(ENTRY, due_date=None), grade)
    assert only_grade.due_date == DAY
    assert (
        update_due_markdown(path, COURSES, [only_grade], today=DAY)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )
    assert write_due_markdown(path, COURSES, [resolve_deadline(ENTRY, grade)], today=DAY)


@pytest.mark.parametrize("kind", ["quiz", "exam"])
def test_same_title_event_does_not_block_todo_migration(tmp_path, kind):
    path = tmp_path / "due.md"
    task = replace(OLD, title="Quiz 1" if kind == "quiz" else "Exam 1")
    event = replace(task, kind=kind, sources=("announcement",))
    assert write_due_markdown(path, COURSES, [task, event], today=DAY)
    before = file_snapshot(path)
    status = update_due_markdown(path, COURSES, [event], today=DAY)
    assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    entry = replace(ENTRY, title=task.title)
    assert write_due_markdown(path, COURSES, [event, entry], today=DAY)
    assert not _checked(path) and path.read_text(encoding="utf-8").count(task.title) == 2


def test_undated_todo_is_not_replaced_by_existing_entry_or_ignored_as_manual(tmp_path):
    path = tmp_path / "due.md"
    task = replace(OLD, title="报告_[A]", due_date=None, due_text="Due (TBD)")
    entry = replace(ENTRY, title=task.title)
    assert write_due_markdown(path, COURSES, [task, entry], today=DAY)
    before = file_snapshot(path)
    assert (
        update_due_markdown(path, COURSES, [entry], today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE
    )
    assert file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [entry, replace(task, due_date=DAY)], today=DAY)
    manual = build_due_markdown(COURSES, [replace(OLD, title="附录")], today=DAY)
    with path.open("a", encoding="utf-8") as f:
        f.write(manual)
    assert write_due_markdown(path, COURSES, [entry], today=DAY.replace(day=25))
    assert "附录" in path.read_text(encoding="utf-8")
