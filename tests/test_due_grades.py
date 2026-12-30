"""成绩行的独立身份、重复日期与勾选保护。"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.deadlines import read_grade_deadlines
from bb_sync.blackboard.models import ContentScan, DeadlineEvidence, DueFileStatus
from bb_sync.core import service
from bb_sync.core.deadline_time import MISSING_DATE, resolve_deadline
from bb_sync.core.due import (
    build_due_markdown,
    merge_grade_deadlines,
    update_due_markdown,
    write_due_markdown,
)
from conftest import file_snapshot, native_assignment
from due_protection_helpers import COURSES, DAY, ENTRY, FIRST, OLD, _checked, _mark
from due_protection_helpers import recheck_scan as recheck_scan


def _grade_table(monkeypatch, course, rows):
    """只模拟浏览器里的原始成绩表，保留整表判重及无日期行处理。"""
    page = Mock()
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url)
    page.evaluate.return_value = rows
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: read_grade_deadlines(page, c) if c == course else [],
    )


@pytest.mark.parametrize("name", ["期末论文", "期末论文提交入口", "_期末论文"])
def test_manual_grade_cannot_date_undated_native(
    recheck_scan, courses, fixed_scan_day, native_deadlines, monkeypatch, name
):
    invoke, path, _ = recheck_scan
    course = courses[0]
    entry = native_assignment(course, title=course.code + name)
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(pages=1, entries=[entry] if c == course else []),
    )
    api, detail = native_deadlines
    [column] = api.return_value
    api.return_value = [
        replace(column, due_at=None, raw=""),
        replace(column, column_id="_99_1", content_id=""),
    ]
    detail.return_value = None
    _grade_table(
        monkeypatch, course, [[entry.title, "Due: None"], ["期末论文", "Due: Dec 27, 2026"]]
    )

    data, items = invoke([])
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and coverage["grade_dates"] == 1
    assert coverage["detail_pages"] == 1 and not coverage["columns_used"]
    assert detail.call_count == 1 and detail.call_args.args[-1] == entry.content_id
    assert len(items) == 2 and all(i["needs_review"] and i["review_reasons"] for i in items)
    [native] = [i for i in items if i["content_id"] == entry.content_id]
    [grade] = [i for i in items if not i["content_id"]]
    assert native["sources"] == ["content"] and not native["deadline_evidence"]
    assert native["due_date"] is None and native["due_time"] is None
    assert grade["sources"] == ["grades"] and grade["due_date"] == "2026-12-27"
    assert grade["due_time"] is None and not grade["date_conflict"]
    [evidence] = grade["deadline_evidence"]
    assert evidence["source"] == "grades" and evidence["date"] == grade["due_date"]
    blocks = path.read_text(encoding="utf-8").split("\n- [ ] ")[1:]
    assert len(blocks) == 2 and all("期末论文" in b for b in blocks)
    [original] = [b for b in blocks if entry.content_id in b]
    [candidate] = [b for b in blocks if "My Grades" in b]
    assert "2026-12-27" not in original and "2026-12-27" in candidate


@pytest.mark.parametrize(
    "checked", [{"todo"}, {"grades"}, {"todo", "grades"}], ids=["todo", "grades", "both"]
)
def test_same_day_grade_and_todo_keep_separate_checks(
    recheck_scan, courses, fixed_scan_day, monkeypatch, checked
):
    """仅凭重名和日期无法区分两条记录，调换成绩表顺序后仍按来源恢复勾选。"""
    invoke, path, _ = recheck_scan
    course = courses[0]
    name = "Assignment 1"
    tasks = scraper.parse_due_entries(
        [{"title": name, "due_text": "Due: Jan 12, 2027 16:00"}], course
    )
    monkeypatch.setattr(
        scraper, "scrape_due_items", lambda p, c, console: tasks if c == course else []
    )
    rows = [[name, "Due: Jan 12, 2027"], [name, "Due: None"]]
    _grade_table(monkeypatch, course, rows)

    def scan(expected):
        data, items = invoke([])
        assert data["due_complete"] and len(items) == 2
        blocks = path.read_text(encoding="utf-8").split("\n- [")[1:]
        assert len(blocks) == 2 and all(name in b for b in blocks)
        sources = ["grades" if "My Grades" in b else "todo" for b in blocks]
        assert set(sources) == {"todo", "grades"}
        assert {s for s, b in zip(sources, blocks, strict=True) if b.startswith("x]")} == expected
        assert all(i["title"] == name and i["due_date"] == "2027-01-12" for i in items)
        assert {(tuple(i["sources"]), i["due_time"], i["needs_review"]) for i in items} == {
            (("todo",), "16:00", False),
            (("grades",), None, True),
        }
        return sources

    initial = scan(set())
    for source in checked:
        _mark(path, initial.index(source))
    scan(checked)
    rows.reverse()
    scan(checked)


def _grade_candidate():
    return resolve_deadline(
        replace(OLD, due_date=None, sources=(), review_reasons=("成绩归属待确认",)),
        DeadlineEvidence("grades", DAY, "Due 10/24/26", grade_title_ambiguous=True),
    )


@pytest.mark.parametrize("checked", ["todo", "grades"])
@pytest.mark.parametrize("legacy", [False, True])
def test_grade_only_check_survives_reordered_identical_rows(tmp_path, legacy, checked):
    """两行连时刻都相同，旧版生成区与无边界清单均可用紧邻的来源行区分。"""
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    first = [OLD, grade]
    if legacy:
        path.write_text(build_due_markdown(COURSES, first, today=DAY), encoding="utf-8")
    else:
        assert write_due_markdown(path, COURSES, first, today=DAY)
    _mark(path, int(checked == "grades"))
    current = [grade, OLD]
    assert write_due_markdown(path, COURSES, current, today=DAY)
    text = path.read_text(encoding="utf-8")
    [line] = _checked(path)
    assert (line + "\n  - 来源 · My Grades" in text) == (checked == "grades")
    assert "旧勾选" not in text
    assert update_due_markdown(path, COURSES, current, today=DAY) == DueFileStatus.UNCHANGED
    _mark(path, int(checked == "todo"), checked=False)
    assert not write_due_markdown(path, COURSES, current, today=DAY)
    assert not _checked(path)


@pytest.mark.parametrize("target", ["todo", "content", "merged", "grades"])
def test_grade_only_check_never_transfers_between_sources(tmp_path, target):
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    combined = resolve_deadline(OLD, *grade.deadline_evidence)
    old = OLD if target == "grades" else grade
    new = {"todo": OLD, "content": ENTRY, "merged": combined, "grades": grade}[target]
    assert write_due_markdown(path, COURSES, [old], today=DAY)
    _mark(path)
    before = file_snapshot(path)
    preview = [new]
    assert (
        update_due_markdown(path, COURSES, preview, dry_run=True, today=DAY)
        == DueFileStatus.DRY_RUN
    )
    assert preview[0].needs_review and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [new], today=DAY)
    assert not _checked(path) and "旧勾选" in path.read_text(encoding="utf-8")
    assert not write_due_markdown(path, COURSES, [new], today=DAY)


@pytest.mark.parametrize("before,after", [(1, 2), (2, 1), (2, 2)])
def test_ambiguous_grade_only_check_isolated_from_todo(tmp_path, before, after):
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    assert write_due_markdown(path, COURSES, [OLD, *([grade] * before)], today=DAY)
    _mark(path)
    _mark(path, 1)
    tasks = [*([grade] * after), OLD]
    assert write_due_markdown(path, COURSES, tasks, today=DAY)
    [line] = _checked(path)
    assert line + "\n  - 来源 · My Grades" not in path.read_text(encoding="utf-8")
    assert not tasks[-1].needs_review
    assert all(any("旧勾选" in r for r in t.review_reasons) for t in tasks[:-1])
    assert not write_due_markdown(path, COURSES, tasks, today=DAY)


@pytest.mark.parametrize("confirmed", [False, True])
def test_checked_todo_needs_a_date_independent_of_grades(tmp_path, confirmed):
    path = tmp_path / "due.md"
    assert write_due_markdown(path, COURSES, [OLD], today=DAY)
    _mark(path)
    item = resolve_deadline(
        replace(ENTRY, due_date=DAY if confirmed else None),
        DeadlineEvidence("grades", DAY, "Due 10/24/26"),
    )
    assert write_due_markdown(path, COURSES, [item], today=DAY)
    assert bool(_checked(path)) == confirmed
    assert ("旧勾选" in path.read_text(encoding="utf-8")) != confirmed


@pytest.mark.parametrize("title", ["TST1001期末论文提交入口", "TST1001_期末论文"])
def test_standalone_grade_can_join_verified_native_by_original_title(tmp_path, title):
    path = tmp_path / "due.md"
    stamp = DeadlineEvidence("grades", DAY, "Due 10/24/26")
    rows = [(title, stamp)]
    assert write_due_markdown(path, COURSES, merge_grade_deadlines(FIRST, [], rows), today=DAY)
    [original] = service.parse_content_tasks([native_assignment(FIRST, title=title)], FIRST)
    [bound] = merge_grade_deadlines(FIRST, [original], rows)
    item = resolve_deadline(bound, DeadlineEvidence("columns", DAY, "10/24/26", "23:59"))
    assert item.title == "期末论文" and "grade_title" not in item.as_dict()
    assert write_due_markdown(path, COURSES, [item], today=DAY)
    assert update_due_markdown(path, COURSES, [item], today=DAY) == DueFileStatus.UNCHANGED


@pytest.mark.parametrize("case", ["duplicate", "seconds", "missing", "checked", "rescheduled"])
def test_protect_standalone_grade_occurrences_and_precision(tmp_path, case):
    path = tmp_path / "due.md"

    def grade(day, clock=""):
        return resolve_deadline(
            replace(OLD, due_date=None, sources=()),
            DeadlineEvidence("grades", day, str(day), clock),
        )

    later = DAY.replace(day=25)
    first = grade(DAY, "17:00:30")
    prior = [first]
    current = [first]
    if case == "duplicate":
        prior.append(first)
    elif case == "seconds":
        current = [grade(DAY, "17:00")]
    elif case == "missing":
        current = []
    elif case == "checked":
        prior.append(grade(later))
    else:
        current = [grade(later)]
    assert write_due_markdown(path, COURSES, prior, today=DAY)
    if case == "checked":
        _mark(path)
    before = file_snapshot(path)
    status = update_due_markdown(path, COURSES, current, today=DAY)
    if case == "rescheduled":
        assert status == DueFileStatus.WRITTEN
    else:
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before


@pytest.mark.parametrize("checked", ["todo", "grades", "neither"])
def test_grade_candidate_cannot_block_unique_content_migration(tmp_path, checked):
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    assert write_due_markdown(path, COURSES, [OLD, grade], today=DAY)
    if checked != "neither":
        _mark(path, int(checked == "grades"))
    tasks = [grade, ENTRY]
    assert write_due_markdown(path, COURSES, tasks, today=DAY)
    assert len(_checked(path)) == int(checked != "neither")
    if checked != "neither":
        assert (ENTRY.content_id in _checked(path)[0]) == (checked == "todo")
    assert "旧勾选" not in path.read_text(encoding="utf-8")
    assert not write_due_markdown(path, COURSES, tasks, today=DAY)


def test_checked_manual_todo_with_a_separate_grade_candidate(tmp_path):
    path = tmp_path / "due.md"
    manual = "- [x] **2026-10-24 截止项** — TST1001 Assignment 1\n"
    path.write_text(manual, encoding="utf-8")
    assert write_due_markdown(path, [FIRST], [OLD, _grade_candidate()], today=DAY)
    [line] = _checked(path)
    assert line + "\n  - 来源 · My Grades" not in path.read_text(encoding="utf-8")
    assert manual in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("checked", [False, True])
def test_split_previous_grade_date_respects_content_guard(tmp_path, checked):
    """之前曾借用成绩日期。拆分后保留旧文件供核对，已勾项只跟随原生 ID。"""
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    empty = replace(ENTRY, due_date=None, review_reasons=(MISSING_DATE,))
    assigned = resolve_deadline(empty, *grade.deadline_evidence)
    assert assigned.due_date == DAY and write_due_markdown(path, COURSES, [assigned], today=DAY)
    if checked:
        _mark(path)
    before = file_snapshot(path)
    status = update_due_markdown(path, COURSES, [empty, grade], today=DAY)
    if checked:
        assert status == DueFileStatus.WRITTEN
        [line] = _checked(path)
        assert ENTRY.content_id in line and "日期未知" in line
    else:
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
