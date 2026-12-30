"""未完成的正文任务、步骤、截止日期和时刻缺失时保留旧清单。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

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
from bb_sync.core.deadline_time import resolve_deadline
from bb_sync.core.due import write_due_markdown
from conftest import file_snapshot, native_assignment, paper_entry, sample_task
from due_protection_helpers import _body_scans, _mark, _progress_task

# 未完成任务与手写笔记


@pytest.fixture
def undated_paper(courses, tmp_path):
    """旧项尚无明确截止日，允许迁移到仅写交付区间的 Content 入口。"""
    path = tmp_path / "due.md"
    path.write_text("## 手写笔记\n保留纸质版。\n", encoding="utf-8")
    paper = replace(sample_task(courses[1], "期末论文"), due_date=None)
    assert write_due_markdown(path, courses, [paper])
    return path


@pytest.mark.parametrize("command", ["due", "run"])
def test_paper_window_cannot_overwrite_existing_todo_day(
    cli, command, courses, previous, monkeypatch
):
    """同一份旧清单已有精确截止日，即使找到论文入口也要拦住仅区间的覆盖。"""
    _mark(previous, checked=False)
    before = file_snapshot(previous)
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda page, c, **kw: ContentScan(
            entries=[paper_entry(c)] if c == courses[1] else [], pages=1
        ),
    )
    data = cli(["--json", command, "--root", str(previous.parent)]).json()
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert not data["due_coverage"][1]["todo_ok"]
    assert file_snapshot(previous) == before


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("outcome", ["missing", "recovered", "changed"])
def test_pending_content_disappears(cli, courses, undated_paper, monkeypatch, command, outcome):
    """即使两次都读到了普通条目，也不能被判为已确认没有旧作业。"""
    course = courses[1]
    paper = paper_entry(course)
    previous = undated_paper
    welcome = ContentEntry(course.bb_id, "_99_1", "Welcome", "Hello", "")
    args = ["--json", command, "--root", str(previous.parent)]
    calls = []

    def scan(page, c, **kw):
        calls.append(c.bb_id)
        if c != course:
            return ContentScan(pages=1)
        n = calls.count(c.bb_id)
        if n == 1 or n == 3 and outcome != "missing":
            entries = [paper]
        elif n == 2 and outcome == "changed":
            entries = [welcome, native_assignment(c)]
        else:
            entries = [welcome]
        return ContentScan(entries=entries, pages=1)

    monkeypatch.setattr(service.content, "scan_content_tree", scan)
    monkeypatch.setattr(service.deadlines, "read_detail_deadline", lambda *a: None)
    assert cli(args).json()["due_complete"]
    before = file_snapshot(previous)
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert calls == ["_1_1", "_2_1", "_1_1", "_2_1", "_2_1"]
    assert [r["content_rechecks"] for r in data["due_coverage"]] == [0, 1]
    assert file_snapshot(previous) == before
    assert "Congratulations" not in result.stderr
    if outcome == "recovered":
        assert data["due_complete"] and data["due_file_status"] == "unchanged"
        assert "期末论文" in result.stderr
    else:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert data["content_failed"] == 1
        assert "_765_1" in result.stderr


def test_pending_guard_only_protects_managed_unchecked_ids(courses, undated_paper):
    course = courses[1]
    previous = undated_paper
    tasks = service.parse_content_tasks([paper_entry(course)], course)
    assert due.write_due_markdown(previous, courses, tasks)
    before = file_snapshot(previous)
    assert due.pending_content_by_course(previous) == {"_2_1": {"_765_1"}}
    assert due.update_due_markdown(previous, courses, []).value == "skipped_incomplete"
    assert file_snapshot(previous) == before
    manual = "- [ ] 笔记 <!-- bb-sync:item _1_1 _777_1 -->"
    text = previous.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **")
    previous.write_text(text + manual + "\n", encoding="utf-8")
    assert not due.pending_content_by_course(previous)
    assert due.write_due_markdown(previous, courses, [])
    assert manual in previous.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["due", "run"])
def test_ambiguous_notice_preserves_clear_preview_and_old_files(
    cli, command, courses, previous, monkeypatch
):
    courses.append(Course("_3_1", "DDA5001"))
    before = file_snapshot(previous)
    notices = [
        {"posted_to": "CSC5010/CEC5000: Combined", "title": "Assignment 2 due December 28, 2026"},
        {"posted_to": "CSC5010", "title": "Assignment 1 due December 27, 2026"},
    ]
    path = previous.parent / "CSC5010" / "announcements.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("之前已确认的公告", encoding="utf-8")
    snapshot = file_snapshot(path)
    monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda p: notices)
    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert file_snapshot(previous) == before and file_snapshot(path) == snapshot
    assert "归属不明确" in result.stderr
    a, b, c = data["due_coverage"]
    assert not a["announcement_ok"] and not b["announcement_ok"] and c["announcement_ok"]
    assert a["ambiguous_announcements"] == b["ambiguous_announcements"] == [notices[0]["title"]]
    assert not c["ambiguous_announcements"]
    items = data["items" if command == "due" else "due_items"]
    assert [(t["course_id"], t["title"]) for t in items] == [("_1_1", "Assignment 1")]


@pytest.mark.parametrize("command", ["due", "run"])
def test_old_entry_recovered_when_first_snapshot_has_no_native(
    cli, command, courses, previous, native_deadlines, monkeypatch
):
    from dataclasses import replace

    api, detail = native_deadlines
    c = courses[0]
    tasks = service.parse_content_tasks([native_assignment(c)], c)
    assert due.write_due_markdown(previous, courses, tasks)
    before = file_snapshot(previous)
    api.return_value.append(replace(api.return_value[0], column_id="_51_1", content_id="_20_1"))
    scans = iter([[], [native_assignment(c)]])
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [])
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, course, **kw: ContentScan(entries=next(scans) if course == c else [], pages=1),
    )
    data = cli(["--json", command, "--root", str(previous.parent)]).json()
    assert api.call_count == 1 and detail.call_count == 1
    assert not data["due_complete"] and file_snapshot(previous) == before
    row = data["due_coverage"][0]
    assert row["content_rechecks"] == 1 and row["unmatched_columns"][0]["content_id"] == "_20_1"


# 正文缩减与写入前复核


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("loss", ["empty", "step", "window", "rule", "recovered"])
def test_pending_content_loses_body(cli, command, courses, tmp_path, monkeypatch, loss):
    paper = paper_entry(courses[1])
    broken = {
        "step": paper.body_text.replace("请在提交纸质版前上传电子版。", ""),
        "rule": paper.body_text.replace("字数不低于2000字。", ""),
        "window": paper.body_text.replace("2026年12月10-11日", "本周"),
    }.get(loss, "")
    calls = []

    def scan(page, course, **kw):
        calls.append(course.bb_id)
        if course != courses[1]:
            return ContentScan(pages=1)
        count = calls.count(course.bb_id)
        full = count == 1 or (count == 3 and loss == "recovered")
        entry = paper if full else replace(paper, body_text=broken)
        return ContentScan(entries=[entry], pages=1)

    monkeypatch.setattr(service.content, "scan_content_tree", scan)
    args = ["--json", command, "--root", str(tmp_path)]
    assert cli(args).json()["due_complete"]
    path = tmp_path / "due.md"
    text = path.read_text(encoding="utf-8")
    assert text.count("  - [ ] ") == 2 and "2000字" in text
    # 保留交付进度和手写区域，单个步骤的勾选不会取消整项保护。
    path.write_text(text.replace("  - [ ] ", "  - [x] ", 1) + "\n自己的笔记\n", encoding="utf-8")
    before = file_snapshot(path)
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert [r["content_rechecks"] for r in data["due_coverage"]] == [0, 1]
    assert calls == ["_1_1", "_2_1", "_1_1", "_2_1", "_2_1"]
    if loss == "recovered":
        assert data["due_complete"]
        assert "  - [x] " in path.read_text(encoding="utf-8")
        assert len(data["due_items" if command == "run" else "items"][0]["deliverables"]) == 2
    else:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert "_765_1" in result.stderr and "正文" in result.stderr
        assert file_snapshot(path) == before


def test_prewrite_checks_same_id_again(courses, tmp_path):
    path = tmp_path / "due.md"
    entry = paper_entry(courses[1])
    [task] = service.parse_content_tasks([entry], courses[1])
    assert due.write_due_markdown(path, courses, [task])
    before = file_snapshot(path)
    for partial in (
        replace(task, deliverables=task.deliverables[:1]),
        replace(task, requirements=()),
        replace(task, due_window=None),
    ):
        assert due.update_due_markdown(path, courses, [partial]) == DueFileStatus.SKIPPED_INCOMPLETE
        assert file_snapshot(path) == before
    # 教师改写要求时，正常更新等量信息。
    changed = replace(task, requirements=("字数不低于3000字",))
    assert due.update_due_markdown(path, courses, [changed]) == DueFileStatus.WRITTEN
    assert "3000字" in path.read_text(encoding="utf-8")


def test_old_time_text_and_secondary_window_are_protected(courses, tmp_path):
    path = tmp_path / "due.md"
    [task] = service.parse_content_tasks([paper_entry(courses[1])], courses[1])
    assert task.due_window
    combined = replace(task, due_date=task.due_window[0], content_due_text="本周课堂提交")
    assert due.write_due_markdown(path, courses, [combined])
    before = file_snapshot(path)
    for changed in [replace(combined, due_window=None), replace(combined, content_due_text="")]:
        assert due.update_due_markdown(path, courses, [changed]) == DueFileStatus.SKIPPED_INCOMPLETE
        assert file_snapshot(path) == before


# 交付步骤与时刻丢失

DATED = "请于2026年12月27日前提交纸质版。"
UNDATED = "请提交纸质版。"


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("case", ["lost", "relative", "recovered", "rescheduled", "checked"])
def test_deadline_hidden_in_step(cli, command, case, courses, tmp_path, monkeypatch):
    second = {
        "relative": "请在第13周课堂上提交纸质版。",
        "rescheduled": DATED.replace("27日", "28日"),
    }.get(case, UNDATED)
    bodies = [DATED, second]
    if case == "recovered":
        bodies.append(DATED)
    calls = _body_scans(monkeypatch, courses[1], bodies)
    args = ["--json", command, "--root", str(tmp_path)]
    assert cli(args).json()["due_file_status"] == "written"
    path = tmp_path / "due.md"
    text = path.read_text(encoding="utf-8")
    assert "**2026-12-27**" in text and "时间原文" not in text
    if case == "checked":
        text = text.replace("- [ ] **", "- [x] **")
    else:
        text = text.replace("  - [ ] ", "  - [x] ")
    path.write_text(text, encoding="utf-8")
    before = file_snapshot(path)
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    recheck = case in ("lost", "relative", "recovered")
    assert len(calls) == 2 + int(recheck)
    assert [c["content_rechecks"] for c in data["due_coverage"]] == [0, int(recheck)]
    if case in ("lost", "relative"):
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert "_765_1" in result.stderr
        assert file_snapshot(path) == before
    elif case == "recovered":
        assert data["due_complete"] and data["due_file_status"] == "unchanged"
        assert file_snapshot(path) == before
    else:
        assert data["due_complete"] and data["due_file_status"] == "written"
        expected = "- [x] **日期未知**" if case == "checked" else "- [ ] **2026-12-28**"
        assert expected in path.read_text(encoding="utf-8")
        assert cli(args).json()["due_file_status"] == "unchanged"


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("marks", ["main", "step", "both"])
@pytest.mark.parametrize(
    "note", ["时间另行通知", "时间另行通知（第一组）", "时间另行通知） — [附件]（A"]
)
def test_nested_time_text_keeps_checks(cli, command, marks, note, courses, tmp_path, monkeypatch):
    text = f"请提交电子版（{note}）。"
    _body_scans(monkeypatch, courses[1], [text])
    args = ["--json", command, "--root", str(tmp_path)]
    assert cli(args).json()["due_file_status"] == "written"
    path = tmp_path / "due.md"
    old = path.read_text(encoding="utf-8")
    assert "**日期未知**（请提交电子版（" in old and "  - [ ] 请提交电子版" in old
    if marks != "step":
        old = old.replace("- [ ] **", "- [x] **")
    if marks != "main":
        old = old.replace("  - [ ] ", "  - [x] ")
    path.write_text(old, encoding="utf-8")
    before = file_snapshot(path)
    for _ in range(2):
        result = cli(args)
        assert result.exit_code == 0, result.stderr
        assert result.json()["due_file_status"] == "unchanged"
        assert file_snapshot(path) == before


@pytest.mark.parametrize("origin", ["grades", "todo", "detail", "columns", "announcement"])
def test_external_date_checked_after_merge_only(courses, tmp_path, origin):
    path = tmp_path / "due.md"
    body = _progress_task(courses[1], UNDATED)
    stamp = DeadlineEvidence(origin, date(2026, 12, 27), "2026-12-27")
    dated = resolve_deadline(body, stamp)
    assert due.write_due_markdown(path, courses, [dated])
    before = file_snapshot(path)
    pending = due.pending_content_details(path)[body.course_id][body.content_id]
    assert not pending.reduced(body)
    assert due.update_due_markdown(path, courses, [dated]) == DueFileStatus.UNCHANGED
    assert due.update_due_markdown(path, courses, [body]) == DueFileStatus.SKIPPED_INCOMPLETE
    assert file_snapshot(path) == before


@pytest.mark.parametrize("external", [False, True])
def test_collapsed_content_date_is_distinct_from_grade(courses, tmp_path, external):
    course = courses[1]
    old = _progress_task(course, DATED)
    revised = _progress_task(course, DATED.replace("27日", "30日"))
    missing = _progress_task(course, UNDATED)
    path = tmp_path / "due.md"
    stamp = DeadlineEvidence("grades", date(2026, 12, 27), "2026-12-27")
    assert due.write_due_markdown(
        path, courses, [resolve_deadline(old, stamp) if external else old]
    )
    before = file_snapshot(path)
    pending = due.pending_content_details(path)[old.course_id][old.content_id]
    assert pending.reduced(missing) and not pending.reduced(revised)
    assert (
        due.update_due_markdown(path, courses, [resolve_deadline(missing, stamp)])
        == DueFileStatus.SKIPPED_INCOMPLETE
    )
    assert file_snapshot(path) == before
    changed = resolve_deadline(revised, stamp)
    assert changed.date_conflict
    assert due.update_due_markdown(path, courses, [changed]) == DueFileStatus.WRITTEN


def test_one_dated_step_does_not_override_ambiguous_timing(courses, tmp_path):
    """正文同时有单日和区间，旧主行日期由 My Grades 提供，原样回放仍完整。"""
    course = courses[1]
    body = _progress_task(course, DATED + "请于2026年12月10-11日课堂提交电子版。")
    assert not body.due_date and not body.due_window
    stamp = DeadlineEvidence("grades", date(2026, 12, 27), "2026-12-27")
    merged = resolve_deadline(body, stamp)
    path = tmp_path / "due.md"
    assert due.write_due_markdown(path, courses, [merged])
    pending = due.pending_content_details(path)[body.course_id][body.content_id]
    assert not pending.reduced(body)
    assert due.update_due_markdown(path, courses, [merged]) == DueFileStatus.UNCHANGED


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("case", ["lost", "restored", "new-clock", "new-day"])
def test_same_day_time_loss(command, case, cli, courses, monkeypatch, tmp_path):
    old = DATED.replace("27日", "27日17:00")
    revised = {
        "lost": DATED,
        "restored": DATED,
        "new-clock": old.replace("17:00", "19:30"),
        "new-day": DATED.replace("27日", "28日"),
    }[case]
    calls = _body_scans(
        monkeypatch, courses[1], [old, revised, old if case == "restored" else revised]
    )
    args = ["--json", command, "--root", str(tmp_path)]
    path = tmp_path / "due.md"
    assert cli(args).json()["due_file_status"] == "written"
    before = file_snapshot(path)
    assert b"17:00" in before[0]
    data = cli(args).json()
    assert len(calls) == 2 + int(case in ("lost", "restored"))
    if case in ("lost", "restored"):
        assert data["due_file_status"] == (
            "unchanged" if case == "restored" else "skipped_incomplete"
        )
        assert file_snapshot(path) == before
    else:
        assert data["due_file_status"] == "written"
        text = path.read_text(encoding="utf-8")
        assert "17:00" not in text and ("19:30" if case == "new-clock" else "2026-12-28") in text
