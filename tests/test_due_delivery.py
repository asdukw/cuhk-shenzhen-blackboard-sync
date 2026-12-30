"""纸质版和电子版的交付步骤、时间窗口与截止证据。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from bb_sync.blackboard.models import ContentEntry, ContentScan, DeadlineEvidence, DueFileStatus
from bb_sync.core import due, scan_content, service
from bb_sync.core.deadline_time import resolve_deadline
from bb_sync.core.due import update_due_markdown, write_due_markdown
from conftest import file_snapshot, paper_entry
from due_protection_helpers import _assignment_notice, _body_scans, _progress_task
from due_protection_helpers import recheck_scan as recheck_scan

_DIGITAL = "请于2026年12月27日17:00前上传电子版。"
_PRINT_WINDOW = "纸质版请于2026年12月28-29日提交。"
_MIXED_STEPS = _DIGITAL + _PRINT_WINDOW
_BOTH = "Please submit a hard copy and a digital copy by Dec 28, 2026."


@pytest.mark.parametrize(
    "previous,partial,recovered",
    [
        (_MIXED_STEPS, _MIXED_STEPS.replace("17:00", ""), False),
        (_MIXED_STEPS, _MIXED_STEPS.replace("17:00", ""), True),
        (_MIXED_STEPS, "请上传电子版。" + _PRINT_WINDOW, False),
        (_MIXED_STEPS, _DIGITAL + "纸质版请提交。", False),
        (_MIXED_STEPS, _DIGITAL + "纸质版请提交。", True),
        (_MIXED_STEPS, _MIXED_STEPS.replace("28-29", "29"), False),
        (_MIXED_STEPS, _MIXED_STEPS.replace("2026年12月28", "12月28"), False),
        (_BOTH, _BOTH.replace(" and a digital copy", ""), False),
    ],
    ids=["clock", "clock-recovered", "day", "window", "window-recovered", "end", "year", "digital"],
)
def test_saved_delivery_loss(
    recheck_scan, courses, fixed_scan_day, monkeypatch, previous, partial, recovered
):
    """没有主日期时仍核对每种交付。勾选子步骤不等于整项完成。"""
    invoke, path, _ = recheck_scan
    calls = _body_scans(
        monkeypatch, courses[1], [previous, partial, previous if recovered else partial]
    )
    path.write_text("手写笔记\n", encoding="utf-8")
    initial, [old] = invoke([])
    assert initial["due_file_status"] == "written"
    text = path.read_text(encoding="utf-8")
    assert "  - [ ] " in text and "手写笔记" in text
    path.write_text(text.replace("  - [ ] ", "  - [x] ", 1), encoding="utf-8")
    before = file_snapshot(path)
    data, [item] = invoke([])
    assert len(calls) == 3
    assert [c["content_rechecks"] for c in data["due_coverage"]] == [0, 1]
    assert file_snapshot(path) == before
    errors = data["due_coverage"][1]["content_errors"]
    if recovered:
        assert data["due_complete"] and data["due_file_status"] == "unchanged"
        assert not errors and item == old
    else:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert any(old["content_id"] in error for error in errors)
        assert (
            item["content_id"] == old["content_id"] and item["deliverables"] != old["deliverables"]
        )


@pytest.mark.parametrize(
    "previous,revised",
    [
        (_DIGITAL, _MIXED_STEPS),
        (_PRINT_WINDOW, _MIXED_STEPS),
        (_MIXED_STEPS, _PRINT_WINDOW + _DIGITAL),
        (_MIXED_STEPS, _MIXED_STEPS.replace("27日17:00", "26日").replace("28-29", "29-30")),
    ],
    ids=["add-window", "add-day", "reorder", "move-both"],
)
def test_saved_delivery_addition(
    recheck_scan, courses, fixed_scan_day, monkeypatch, previous, revised
):
    """增加另一种交付、前后换序和老师改期都应正常更新，原样重跑保持稳定。"""
    invoke, path, _ = recheck_scan
    calls = _body_scans(monkeypatch, courses[1], [previous, revised])
    assert invoke([])[0]["due_file_status"] == "written"
    for status in ("written", "unchanged"):
        data, [item] = invoke([])
        assert data["due_complete"] and data["due_file_status"] == status
        assert all(not c["content_rechecks"] for c in data["due_coverage"])
        assert item["needs_review"] and not item["date_conflict"]
        assert item["due_date"] is None and item["due_window"] is None
        assert set(item["deliverables"]) == set(revised.rstrip("。").split("。"))
        text = path.read_text(encoding="utf-8")
        assert all(step in text for step in item["deliverables"])
    assert len(calls) == 3


@pytest.mark.parametrize(
    "first,revised,lost",
    [
        (
            "请于2026年12月27日17:00前提交纸质版和电子版。",
            "请于2026年12月27日17:00前提交电子版和纸质版。",
            False,
        ),
        (_BOTH, _BOTH.replace(" and a digital copy", ""), True),
    ],
    ids=["reorder", "drop-digital"],
)
def test_joint_delivery_recheck(
    recheck_scan, courses, fixed_scan_day, monkeypatch, first, revised, lost
):
    """首读漏掉旧作业 B。找回 B 时，对比 A 同一句中的交付对象，不能只看第一种。"""
    invoke, path, _ = recheck_scan
    course = courses[1]
    a = replace(paper_entry(course), title="Paper A", body_text=first)
    b = replace(a, title="Paper B", body_text=_DIGITAL, content_id="_789_1")
    scans = iter([[b], [a], [replace(a, body_text=revised), b]])

    def read(page, c, **kwargs):
        return ContentScan(pages=1, entries=next(scans) if c == course else [])

    monkeypatch.setattr(service.content, "scan_content_tree", read)
    assert invoke([])[0]["due_file_status"] == "written"
    before = file_snapshot(path)
    data, items = invoke([])
    coverage = data["due_coverage"][1]
    assert coverage["content_rechecks"] == 1
    if lost:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert any(a.content_id in e and "电子版" in e for e in coverage["content_errors"])
        assert file_snapshot(path) == before
        [preview] = items
        assert (
            preview["content_id"] == a.content_id and "digital copy" in preview["content_due_text"]
        )
    else:
        assert data["due_complete"] and data["due_file_status"] == "written"
        assert not coverage["content_errors"]
        assert {i["content_id"] for i in items} == {a.content_id, b.content_id}
        assert "电子版和纸质版" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("deadline", ["", "截止日期为2026年12月27日。"])
@pytest.mark.parametrize("remaining", ["纸质版", "电子版"])
def test_undated_joint_step_cannot_lose_one_copy(tmp_path, courses, deadline, remaining):
    """正文另列统一截止日或未定日期时，交付对象仍须各自保留。"""
    path = tmp_path / "due.md"
    old = _progress_task(courses[1], "请提交纸质版和电子版。" + deadline)
    revised = _progress_task(courses[1], f"请提交{remaining}。" + deadline)
    reordered = _progress_task(courses[1], "请提交电子版和纸质版。" + deadline)
    assert len(old.deliverables) == len(revised.deliverables) == 1
    assert scan_content.content_reduced(old, revised)
    assert not scan_content.content_reduced(old, reordered)
    assert write_due_markdown(path, courses, [old])
    before = file_snapshot(path)
    assert update_due_markdown(path, courses, [revised]) == DueFileStatus.SKIPPED_INCOMPLETE
    assert file_snapshot(path) == before
    assert update_due_markdown(path, courses, [reordered]) == DueFileStatus.WRITTEN


@pytest.mark.parametrize(
    "change",
    ["seconds", "year", "swapped", "clock", "checked", "reschedule", "unchanged"],
)
def test_mixed_delivery_recovered_from_legacy_steps(courses, tmp_path, change):
    """旧清单没有时间摘录时，从子步骤核对精度。手写区同名交付不能作证。"""
    course = courses[1]
    path = tmp_path / "due.md"
    text = _MIXED_STEPS.replace("17:00", "17:00:30")
    body = {
        "seconds": _MIXED_STEPS,
        "year": text.replace("2026年", "", 1),
        "swapped": text.replace("电子版", "X").replace("纸质版", "电子版").replace("X", "纸质版"),
        "clock": text.replace("17:00:30", ""),
        "checked": text.replace("17:00:30", ""),
        "reschedule": text.replace("27日17:00:30", "26日"),
    }.get(change, text)
    assert write_due_markdown(path, courses, [_progress_task(course, text)])
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    prior = "".join(line for line in lines if not line.startswith("  - 时间原文 · "))
    assert "- [ ] **日期未知**" in prior
    prior = prior.replace("  - [ ] ", "  - [x] ", 1)
    if change == "checked":
        prior = prior.replace("- [ ] **", "- [x] **")
    path.write_text(
        prior + "手写笔记\n  - [ ] 请于2026年12月27日17:00:30前上传电子版\n", encoding="utf-8"
    )
    before = file_snapshot(path)
    current = _progress_task(course, body)
    if change in {"checked", "reschedule", "unchanged"}:
        assert update_due_markdown(path, courses, [current]) == DueFileStatus.WRITTEN
        assert "手写笔记" in path.read_text(encoding="utf-8")
        assert update_due_markdown(path, courses, [current]) == DueFileStatus.UNCHANGED
    else:
        for preview in (True, False):
            assert (
                update_due_markdown(path, courses, [current], dry_run=preview)
                == DueFileStatus.SKIPPED_INCOMPLETE
            )
            assert file_snapshot(path) == before


@pytest.mark.parametrize(
    "case", ["retained", "grade-lost", "clock-lost", "window-lost", "old-conflict"]
)
def test_mixed_delivery_before_and_after_source_merge(tmp_path, courses, case):
    course = courses[1]
    path = tmp_path / "due.md"
    old = _progress_task(course, _DIGITAL)
    body = _MIXED_STEPS
    grade = DeadlineEvidence("grades", date(2026, 12, 27), "Due: Dec 27, 2026")
    if case == "old-conflict":
        extra = _DIGITAL.replace("17:00", "19:00").replace("电子版", "纸质版")
        old = _progress_task(course, _DIGITAL + extra)
        assert old.date_conflict
        body += extra
    else:
        if case == "window-lost":
            old = _progress_task(course, body)
            body = _DIGITAL + "纸质版请提交。"
        old = resolve_deadline(old, grade)
        if case == "clock-lost":
            body = body.replace("17:00", "")
    assert write_due_markdown(path, courses, [old])
    before = file_snapshot(path)
    revised = _progress_task(course, body)
    saved = due.pending_content_details(path)[course.bb_id][old.content_id]
    assert saved.reduced(revised) == (case in {"clock-lost", "window-lost"})
    if case not in {"old-conflict", "grade-lost"}:
        revised = resolve_deadline(revised, grade)
    if case in {"retained", "old-conflict"}:
        assert update_due_markdown(path, courses, [revised]) == DueFileStatus.WRITTEN
        assert update_due_markdown(path, courses, [revised]) == DueFileStatus.UNCHANGED
    else:
        assert update_due_markdown(path, courses, [revised]) == DueFileStatus.SKIPPED_INCOMPLETE
        assert file_snapshot(path) == before


@pytest.mark.parametrize("case", ["rescheduled", "clipped"])
@pytest.mark.parametrize("change", ["unchanged", "new-task", "lost-paper", "lost-digital"])
def test_saved_split_delivery_round_trip(
    recheck_scan, courses, fixed_scan_day, monkeypatch, case, change
):
    """时间摘录拆句后，不要将旧日期或截断的半句再算成一次交付。"""
    invoke, path, _ = recheck_scan
    if case == "rescheduled":
        digital = "请于2026年12月27日17:00前上传电子版"
        paper = "纸质版请于2026年12月28日提交。纸质版延期至2026年12月29日17:00"
        body = f"{digital}，{paper}。"
        stamp = ("2026-12-29", "17:00")
    else:
        digital = (
            "Please submit a digital copy of your final group report via Blackboard "
            "by December 27, 2026 at 17:00"
        )
        paper = "submit a hard copy to my office by December 28, 2026 at 18:00"
        body = f"{digital} and {paper}."
        assert body[:160].endswith("2026 at")
        stamp = ("2026-12-28", "18:00")
    course = courses[1]
    entry = ContentEntry(course.bb_id, "_33_1", "期末论文", body, "")

    def read(page, current, **kwargs):
        return ContentScan(pages=1, entries=[entry] if current == course else [])

    monkeypatch.setattr(service.content, "scan_content_tree", read)
    path.write_text("手写笔记\n", encoding="utf-8")
    initial, [old] = invoke([])
    assert initial["due_complete"] and initial["due_file_status"] == "written"
    assert {(e["date"], e["time"]) for e in old["deadline_evidence"]} == {
        ("2026-12-27", "17:00"),
        stamp,
    }
    if case == "clipped":
        assert old["deliverables"] == [body[:160]]
    before = file_snapshot(path)

    lost = change in {"lost-paper", "lost-digital"}
    if lost:
        entry = replace(entry, body_text=digital if change == "lost-paper" else paper)
    notices = [_assignment_notice(courses[0])] if change == "new-task" else []
    data, items = invoke(notices)
    assert [c["content_rechecks"] for c in data["due_coverage"]] == [0, int(lost)]
    if lost:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert any(entry.content_id in e for e in data["due_coverage"][1]["content_errors"])
        [preview] = items
        assert preview["content_id"] == entry.content_id
        assert preview["deliverables"] != old["deliverables"]
        assert file_snapshot(path) == before
        return

    assert data["due_complete"] and old in items
    if change == "new-task":
        assert data["due_file_status"] == "written" and len(items) == 2
        text = path.read_text(encoding="utf-8")
        assert "期末论文" in text and "Assignment 1" in text and "手写笔记" in text
        before = file_snapshot(path)
        data, repeated = invoke(notices)
        assert data["due_complete"] and repeated == items
    else:
        assert items == [old]
    assert data["due_file_status"] == "unchanged" and file_snapshot(path) == before


@pytest.mark.parametrize(
    "revision,expected",
    [
        ("纸质版延期至2026年12月29日17:00", {("2026-12-28", None), ("2026-12-29", "17:00")}),
        ("现统一延期至2026年12月29日17:00", {("2026-12-29", "17:00")}),
        ("", None),
        ("纸质版延期至2026年12月29日", None),
    ],
    ids=["printed", "both", "missing", "lost-clock"],
)
def test_paired_deadline_clarification(
    recheck_scan, courses, fixed_scan_day, monkeypatch, revision, expected
):
    """未注明副本的改期先提示核对。明确归属后可更新，整条改期或精确时刻丢失时仍保护清单。"""
    invoke, path, _ = recheck_scan
    head = "请于2026年12月27日和12月28日分别提交纸质版和电子版。"
    first = head + "现延期至2026年12月29日17:00。"
    _body_scans(monkeypatch, courses[1], [first, first, head + revision])
    data, [old] = invoke([])
    assert data["due_complete"] and data["due_file_status"] == "written"
    assert old["needs_review"] and old["date_conflict"] and old["due_date"] is None
    assert {(r["date"], r["time"]) for r in old["deadline_evidence"]} == {
        ("2026-12-27", None),
        ("2026-12-28", None),
        ("2026-12-29", "17:00"),
    }
    assert "现延期至2026年12月29日17:00" in path.read_text(encoding="utf-8")
    before = file_snapshot(path)
    same, [repeated] = invoke([])
    assert repeated == old and same["due_file_status"] == "unchanged"
    assert file_snapshot(path) == before
    updated, [task] = invoke([])
    check = updated["due_coverage"][1]
    if expected is None:
        assert check["content_rechecks"] == 1 and check["content_errors"]
        assert not updated["due_complete"] and updated["due_file_status"] == "skipped_incomplete"
        assert file_snapshot(path) == before
        return
    assert updated["due_complete"] and updated["due_file_status"] == "written"
    assert not check["content_rechecks"]
    assert {(r["date"], r["time"]) for r in task["deadline_evidence"]} == expected
    assert task["needs_review"] == (len(expected) > 1)
    assert revision in path.read_text(encoding="utf-8")
    assert invoke([])[0]["due_file_status"] == "unchanged"
