"""重名任务、跨学期课程和手动勾选的归属与撤回。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import (
    ContentEntry,
    ContentScan,
    Course,
    DeadlineEvidence,
    DueFileStatus,
)
from bb_sync.core import due, service
from bb_sync.core.deadline_time import MISSING_DATE
from bb_sync.core.due import (
    build_due_markdown,
    merge_due_items,
    merge_grade_deadlines,
    update_due_markdown,
    write_due_markdown,
)
from conftest import file_snapshot
from due_protection_helpers import COURSES, DAY, ENTRY, FIRST, OLD, SECOND, _checked, _mark

DISTINCT_TITLES = [
    ("Lab 1-2", "Lab 12"),
    ("Lab 1 2", "Lab 12"),
    ("Project C", "Project C++"),
    ("Project α", "Project β"),
    ("Project 甲", "Project 甲あ"),
    ("HW 1-2", "HW 12"),
    ("Assignment 5", "Homework assignment 4"),
]


@pytest.mark.parametrize(("title", "other"), DISTINCT_TITLES)
def test_checkbox_cannot_transfer_via_transient_content_link(tmp_path, title, other):
    """先勾 To Do，下一次两项共存，最后只剩另一份原生作业。"""
    path = tmp_path / "due.md"
    todo = replace(OLD, title=title)
    entry = replace(ENTRY, title=other, provider="blackboard")
    assert write_due_markdown(path, [FIRST], [todo], today=DAY)
    _mark(path)
    both = merge_due_items([todo], [], [entry])
    assert write_due_markdown(path, [FIRST], both, today=DAY)
    [checked] = _checked(path)
    assert checked.endswith(title) and both == [todo, entry]
    assert write_due_markdown(path, [FIRST], merge_due_items([], [], [entry]), today=DAY)
    assert not _checked(path)
    assert f"{other} <!-- bb-sync:item _1_1 _11_1 -->" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(("title", "other"), DISTINCT_TITLES)
def test_grade_cannot_resolve_a_different_tasks_missing_date(title, other):
    entry = replace(ENTRY, title=title, due_date=None, review_reasons=(MISSING_DATE,))
    stamp = DeadlineEvidence("grades", DAY, "Due 10/24/26")
    task, separate = merge_grade_deadlines(FIRST, [entry], [(f"{FIRST.code}_{other}", stamp)])
    assert task == entry and task.needs_review
    assert separate.sources == ("grades",) and separate.needs_review
    assert separate.due_date == DAY and separate.deadline_evidence == (stamp,)


@pytest.mark.parametrize(("title", "other"), DISTINCT_TITLES)
def test_same_day_notice_is_not_an_alias_by_date_or_number_alone(title, other):
    todo = replace(OLD, title=title)
    stamp = DeadlineEvidence("announcement", DAY, "截止时间为 17:00", "17:00")
    notice = replace(
        OLD, title=other, kind="assignment", sources=("announcement",), deadline_evidence=(stamp,)
    )
    assert merge_due_items([todo], [notice]) == [todo, notice]
    first = replace(notice, title=title)
    assert merge_due_items([], [first, notice]) == [first, notice]


@pytest.mark.parametrize(
    ("title", "other"),
    [
        ("Assignment1", "Assignment 1"),
        ("Homework assignment 01", "HW #1"),
        (
            "Final Project – Final Report and Source Code",
            "Final Project – Final Report and Source Code",
        ),
    ],
)
def test_unambiguous_titles_keep_identity_across_sources(tmp_path, title, other):
    path = tmp_path / "due.md"
    todo = replace(OLD, title=title)
    assert write_due_markdown(path, [FIRST], [todo], today=DAY)
    _mark(path)
    entry = replace(ENTRY, title=other)
    notice = replace(OLD, title=other, kind="assignment", sources=("announcement",))
    merged = merge_due_items([todo], [notice], [entry])
    stamp = DeadlineEvidence("grades", DAY, "Due 10/24/26")
    [item] = merge_grade_deadlines(FIRST, merged, [(f"{FIRST.code}_{other}", stamp)])
    assert item.sources == ("todo", "announcement", "content", "grades")
    assert not item.aliases and not item.needs_review
    assert write_due_markdown(path, [FIRST], [item], today=DAY)
    [checked] = _checked(path)
    assert checked.endswith(f"{title} <!-- bb-sync:item _1_1 _11_1 -->")


def test_legacy_alias_requires_review_and_excludes_ranges():
    todo = replace(OLD, title="Assignment 5", sources=())
    notice = replace(todo, title="Homework assignment 4", kind="assignment")
    [legacy] = merge_due_items([todo], [notice])
    assert legacy.aliases == (notice.title,) and legacy.needs_review
    for labeled in (replace(todo, sources=("todo",)), replace(todo, due_text="Due 10/24/26")):
        assert merge_due_items([labeled], [notice]) == [labeled, notice]
    for other in ("Assignment 4", "Assignment 1-2", "HW 3"):
        task = replace(notice, title=other)
        assert merge_due_items([todo], [task]) == [todo, task]


@pytest.mark.parametrize("title", ["TST1001αPaper", "TST1001--αPaper"])
def test_grade_prefix_must_have_a_clear_separator(title):
    task = replace(ENTRY, title="αPaper", due_date=None, review_reasons=(MISSING_DATE,))
    stamp = DeadlineEvidence("grades", DAY, "Due 10/24/26")
    result, separate = merge_grade_deadlines(FIRST, [task], [(title, stamp)])
    assert result == task and separate.sources == ("grades",)


def test_unresolved_todo_evidence_remains_visible_in_markdown():
    stamp = DeadlineEvidence("todo", None, "Due Q4 or 25:00")
    task = replace(
        OLD,
        due_date=None,
        deadline_evidence=(stamp,),
        review_reasons=("To Do 的日期待确认",),
    )
    assert f"To Do · {stamp.text}" in build_due_markdown([FIRST], [task], today=DAY)


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("same_date", [True, False])
@pytest.mark.parametrize("content", [True, False])
def test_checked_course_id_cannot_follow_course_code(tmp_path, legacy, same_date, content):
    path = tmp_path / "due.md"
    if legacy:
        path.write_text(build_due_markdown(COURSES, [OLD], today=DAY), encoding="utf-8")
    else:
        write_due_markdown(path, COURSES, [OLD], today=DAY)
    _mark(path)
    target = replace(
        ENTRY if content else OLD,
        course_id=SECOND.bb_id,
        course_title=SECOND.title,
        due_date=DAY if same_date else DAY.replace(year=2027),
    )
    before = path.read_bytes()
    preview = [target]
    assert update_due_markdown(path, COURSES, preview, dry_run=True) == DueFileStatus.DRY_RUN
    assert before == path.read_bytes() and preview[0].needs_review
    assert write_due_markdown(path, COURSES, [target], today=DAY)
    assert not _checked(path) and "旧勾选" in path.read_text(encoding="utf-8")
    # 旧行已消失，第二次刷新不能抹去尚未核对的提示。
    assert not write_due_markdown(path, COURSES, [target], today=DAY)
    _mark(path)
    assert write_due_markdown(path, COURSES, [target], today=DAY)
    assert len(_checked(path)) == 1 and "旧勾选" not in path.read_text(encoding="utf-8")


def test_exact_course_and_alias_wins_over_other_term(tmp_path):
    path = tmp_path / "due.md"
    write_due_markdown(path, COURSES, [OLD], today=DAY)
    _mark(path)
    # 两门同代码、同日期、同标题的课，课程链接足以消歧。
    same = replace(ENTRY, title="HW1")
    other = replace(same, course_id=SECOND.bb_id, course_title=SECOND.title)
    write_due_markdown(path, COURSES, [other, same], today=DAY)
    [line] = _checked(path)
    assert "<!-- bb-sync:item _1_1 _11_1 -->" in line
    assert not write_due_markdown(path, COURSES, [other, same], today=DAY)


@pytest.mark.parametrize("scenario", ["other-id", "two-new", "two-old", "date", "unknown"])
def test_ambiguous_migration_never_marks_a_task(tmp_path, scenario):
    path = tmp_path / "due.md"
    old = [ENTRY if scenario == "other-id" else OLD]
    if scenario == "two-old":
        old.append(replace(OLD, due_date=DAY.replace(day=25)))
    write_due_markdown(path, COURSES, old, today=DAY)
    _mark(path)
    tasks = [replace(ENTRY, content_id="_22_1")]
    if scenario == "two-new":
        tasks.append(ENTRY)
    elif scenario == "two-old":
        # 旧清单还有另一项未完成，先保护两行。确认两项都完成后再验证勾选归属。
        before = file_snapshot(path)
        status = update_due_markdown(path, COURSES, tasks, today=DAY)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
        assert len(_checked(path)) == 1 and "- [ ] **2026-10-25**" in before[0].decode()
        _mark(path, 1)
    elif scenario == "date":
        tasks[0] = replace(tasks[0], due_date=DAY.replace(year=2027))
    elif scenario == "unknown":
        tasks[0] = replace(tasks[0], due_date=None)
    assert write_due_markdown(path, COURSES, tasks, today=DAY)
    assert not _checked(path) and all(t.needs_review for t in tasks)


@pytest.mark.parametrize(
    ("title", "other", "kind"),
    [
        ("Lecture 5 Quiz 1", "Lecture 5 Quiz 2", "quiz"),
        ("Quiz（1）", "Quiz（2）", "quiz"),
        ("Final Exam", "Midterm Exam", "exam"),
        ("Final Exam", "Final Exam Reminder", "exam"),
        ("Assignment 1", "Lab 1", "task"),
        ("Project 1", "Assignment 1", "task"),
    ],
)
def test_only_whole_task_matches(tmp_path, title, other, kind):
    path = tmp_path / "due.md"
    tasks = [replace(OLD, title=s, kind=kind) for s in (title, other)]
    write_due_markdown(path, COURSES, tasks, today=DAY)
    _mark(path)
    assert not write_due_markdown(path, COURSES, tasks, today=DAY)
    assert len(_checked(path)) == 1


@pytest.mark.parametrize("mode", ["missing-date", "wrong-date", "multiple-courses", "content"])
def test_manual_task_with_insufficient_identity_stays_open(tmp_path, mode):
    path = tmp_path / "due.md"
    day = "2027-10-24" if mode == "wrong-date" else str(DAY)
    prefix = "" if mode == "missing-date" else f"**{day} 截止项** — "
    manual = f"- [x] {prefix}TST1001 Homework 1（已提前完成）。\n"
    path.write_text(manual, encoding="utf-8")
    courses = COURSES if mode == "multiple-courses" else [FIRST]
    items = [ENTRY if mode == "content" else OLD]
    assert write_due_markdown(path, courses, items, today=DAY)
    assert not _checked(path) and items[0].needs_review
    assert manual in path.read_text(encoding="utf-8")


def test_uncheck_overrides_old_manual_record_and_outside_markers(tmp_path):
    path = tmp_path / "due.md"
    manual = "- [x] **2026-10-24 截止项** — TST1001 Assignment 1\n"
    path.write_text(manual, encoding="utf-8")
    write_due_markdown(path, [FIRST], [OLD], today=DAY)
    assert len(_checked(path)) == 1
    _mark(path, checked=False)
    assert not write_due_markdown(path, [FIRST], [OLD], today=DAY)
    assert not _checked(path)
    copy = build_due_markdown([FIRST], [ENTRY], today=DAY).replace("- [ ] **", "- [x] **")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(copy)
    assert write_due_markdown(path, [FIRST], [ENTRY], today=DAY)
    assert not _checked(path)


def test_step_keeps_course_and_content_identity(tmp_path):
    path = tmp_path / "due.md"
    first = replace(ENTRY, deliverables=("交报告", "交幻灯片"))
    second = replace(first, course_id=SECOND.bb_id, course_title=SECOND.title)
    write_due_markdown(path, COURSES, [first, second], today=DAY)
    _mark(path)
    text = path.read_text(encoding="utf-8").replace("  - [ ] 交报告", "  - [x] 交报告", 1)
    path.write_text(text, encoding="utf-8")
    revised = replace(
        first, title="新版报告", due_date=DAY.replace(day=25), deliverables=("提交纸质版", "交报告")
    )
    write_due_markdown(path, COURSES, [second, revised], today=DAY)
    [row] = _checked(path)
    assert "新版报告" in row
    text = path.read_text(encoding="utf-8")
    assert text.count("  - [x]") == 1 and text.index("新版报告") < text.index("  - [x] 交报告")


# 跨学期及同日场次的勾选


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("manual", [False, True], ids=["old-todo", "manual-no-id"])
def test_checkbox_never_moves_across_terms(cli, command, courses, tmp_path, monkeypatch, manual):
    """两门同代码的课仍在扫描范围内，旧课程勾选和无归属的手写记录都不能自动完成新作业。"""
    courses[:] = [Course("_1_1", "TST1001 Fall 2097"), Course("_2_1", "TST1001 Fall 2098")]
    old, new = courses
    path = tmp_path / "due.md"
    if manual:
        saved = "- [x] TST1001 Assignment 1\n"
    else:
        [prior] = scraper.parse_due_entries(
            [{"title": "Assignment 1", "due_text": "Due 10/24/2097"}], old
        )
        assert due.write_due_markdown(path, courses, [prior])
        saved = path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **", 1)
    note = "## 我的笔记\n本学期需重新提交。\n"
    path.write_text(saved + "\n" + note, encoding="utf-8")

    entry = ContentEntry(new.bb_id, "_88_1", "Assignment 1", "Due October 24, 2098.", "")
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(entries=[entry] if c == new else [], pages=1),
    )
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert data["due_complete"] and data["due_file_status"] == "written"
    assert {r["course_id"] for r in data["due_coverage"]} == {old.bb_id, new.bb_id}
    [task] = data["items" if command == "due" else "due_items"]
    assert (task["course_id"], task["content_id"], task["due_date"]) == (
        new.bb_id,
        entry.content_id,
        "2098-10-24",
    )
    managed, manual_notes = path.read_text(encoding="utf-8").split("<!-- bb-sync:end -->")
    assert note in manual_notes
    if manual:
        assert saved in manual_notes
    assert "- [ ] **2098-10-24**" in managed and "- [x] **" not in managed
    assert task["needs_review"] and task["review_reasons"] and data["review_count"] == 1
    assert "待核对" in managed


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("notice_title", ["Quiz 2", "Quiz 1"])
def test_same_day_quiz_checks_stay_independent(
    cli, command, courses, tmp_path, monkeypatch, notice_title
):
    """同日的 To Do 和测验公告各有自己的勾选，重复公告只保留一次。"""
    courses[:] = [Course("_1_1", "TST1001")]
    [course] = courses
    todo = scraper.parse_due_entries([{"title": "Quiz 1", "due_text": "Due 04/15/2098"}], course)
    notice = {
        "posted_to": course.title,
        "title": notice_title,
        "body": f"{notice_title} will be held on April 15, 2098.",
    }
    monkeypatch.setattr(scraper, "scrape_due_items", lambda *a: todo)
    monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda p: [notice, dict(notice)])

    args = ["--json", command, "--root", str(tmp_path)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    items = data["items" if command == "due" else "due_items"]
    assert data["due_complete"] and len(items) == 2
    assert {(t["kind"], t["title"], t["due_date"], tuple(t["sources"])) for t in items} == {
        ("task", "Quiz 1", "2098-04-15", ("todo",)),
        ("quiz", notice_title, "2098-04-15", ("announcement",)),
    }
    path = tmp_path / "due.md"
    text = path.read_text(encoding="utf-8")
    rows = [s for s in text.splitlines() if s.startswith("- [ ] **")]
    assert len(rows) == 2 and rows[0] != rows[1]
    for row in rows:
        path.write_text(text.replace(row, row.replace("[ ]", "[x]", 1), 1), encoding="utf-8")
        before = file_snapshot(path)
        refresh = cli(args)
        assert refresh.exit_code == 0, refresh.stderr
        assert refresh.json()["due_file_status"] == "unchanged"
        assert file_snapshot(path) == before
