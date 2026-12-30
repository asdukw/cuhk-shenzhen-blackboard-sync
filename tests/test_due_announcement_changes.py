"""作业、测验和考试公告的改期、撤回和替换。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from bb_sync.blackboard.models import ContentScan
from bb_sync.core import service
from conftest import file_snapshot, paper_entry
from due_protection_helpers import _assignment_notice, _checked, _mark
from due_protection_helpers import recheck_scan as recheck_scan


@pytest.mark.parametrize(
    ("correction", "day"),
    [
        ("has been cancelled.", None),
        ("has been moved to December 29, 2098.", "2098-12-29"),
        ("will go ahead despite the cancellation of the lecture.", "2098-12-27"),
    ],
)
def test_recheck_distinguishes_changes_to_other_course_event(
    recheck_scan, courses, correction, day
):
    invoke, path, _ = recheck_scan
    a, b = courses
    lost = _assignment_notice(a)
    old = dict(_assignment_notice(b), title="Quiz 1", body_markdown="Quiz 1 on December 27, 2098.")
    assert invoke([lost, old])[0]["due_complete"]
    revised = dict(old, body_markdown=f"Quiz 1 on December 27, 2098 {correction}")
    doc, items = invoke([old], [lost, revised])
    assert doc["due_complete"]
    assert [c["announcement_rechecks"] for c in doc["due_coverage"]] == [1, 1]
    assert [i["due_date"] for i in items if i["course_id"] == b.bb_id] == ([day] if day else [])
    rows = path.read_text(encoding="utf-8").splitlines()
    assert any("Quiz 1" in line for line in rows if line.startswith("- [ ] ")) == bool(day)


@pytest.mark.parametrize("cancel_exam", [False, True], ids=["lecture", "exam"])
def test_only_exam_cancellation_retires_saved_exam(
    recheck_scan, courses, fixed_scan_day, cancel_exam
):
    invoke, path, _ = recheck_scan
    old = dict(
        posted_to=courses[0].title,
        title="期末考试",
        body_markdown="期末考试将于12月27日举行。",
        posted_on="December 10, 2026",
    )
    data, [exam] = invoke([old])
    assert data["due_complete"] and exam["kind"] == "exam" and exam["due_date"] == "2026-12-27"
    text = (
        "原定于12月27日举行的期末考试已取消。"
        if cancel_exam
        else "期末考试将于12月27日举行，取消当天的讲座。"
    )
    newer = dict(old, body_markdown=text, posted_on="December 11, 2026")
    data, items = invoke([old, newer])
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and not coverage["announcement_rechecks"]
    saved = path.read_text(encoding="utf-8")
    if cancel_exam:
        [change] = coverage["event_changes"]
        assert change["cancelled"] and change["old_date"] == exam["due_date"]
        assert not items and "2026-12-27 → 已取消" in saved and "- [ ] **" not in saved
    else:
        assert items == [exam] and "event_changes" not in coverage
        assert "- [ ] **2026-12-27**" in saved and "已取消" not in saved


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize(
    ("suffix", "day", "clock"),
    [
        (". The deadline for Assignment 1 will not be extended to December 29, 2026.", 27, "17:00"),
        (" even though the lecture has been moved to December 29, 2026.", 27, "17:00"),
        (". Feedback on your submission will be available on December 29 at 8pm.", 27, "17:00"),
        (
            ". The deadline for Assignment 1 has been extended to December 29, 2026 at 19:00.",
            29,
            "19:00",
        ),
    ],
    ids=["no_extension", "lecture_moved", "feedback", "real_extension"],
)
def test_revised_assignment_deadline(
    recheck_scan, courses, fixed_scan_day, monkeypatch, source, suffix, day, clock
):
    """同一条作业连续同步，只用明确指向该作业的改期更新截止日和时刻。"""
    invoke, path, _ = recheck_scan
    course = courses[0]
    first = "Assignment 1 is due December 27, 2026 at 17:00"

    def check(text, expected_day, expected_time):
        if source == "content":
            entry = replace(paper_entry(course), title="Assignment 1", body_text=text)
            monkeypatch.setattr(
                service.content,
                "scan_content_tree",
                lambda p, c, **kw: ContentScan(entries=[entry] if c == course else [], pages=1),
            )
            data, [item] = invoke([])
        else:
            notice = dict(
                _assignment_notice(course), posted_on="December 10, 2026", body_markdown=text
            )
            data, [item] = invoke([notice])
        assert data["due_complete"] and not data["date_conflicts"]
        assert item["sources"] == [source] and item["title"] == "Assignment 1"
        expected = f"2026-12-{expected_day}"
        assert (item["due_date"], item["due_time"]) == (expected, expected_time)
        assert {(e["date"], e["time"]) for e in item["deadline_evidence"]} == {
            (expected, expected_time)
        }
        assert f"- [ ] **{expected}**（{expected_time} · " in path.read_text(encoding="utf-8")

    check(first + ".", 27, "17:00")
    check(first + suffix, day, clock)


@pytest.mark.parametrize("mode", ["same", "changed", "different_clock", "real_deadline"])
def test_old_grade_release_clock_requires_identical_evidence(recheck_scan, courses, mode):
    invoke, path, _ = recheck_scan
    a = courses[0]
    text = "Assignment 1 is due December 27, 2098, and results will be posted at 8PM."
    fresh = dict(_assignment_notice(a), body_markdown=text)
    # 模拟旧版把发布时间写入标题行。摘录和当前公告完全一致时才可自动校正。
    old = dict(fresh, body_markdown=text.replace("2098,", "2098 at 20:00,"))
    assert invoke([old])[0]["due_complete"]
    prior = path.read_text(encoding="utf-8")
    assert "20:00 · " in prior
    if mode != "real_deadline":
        prior = prior.replace(old["body_markdown"], text)
    if mode == "different_clock":
        prior = prior.replace("20:00 · ", "19:00 · ")
    path.write_text(prior, encoding="utf-8")
    if mode == "changed":
        fresh = dict(fresh, body_markdown=text.replace("posted", "released"))
    if mode == "same":
        data, items = invoke([fresh])
        assert data["due_complete"] and data["due_file_status"] == "written"
        assert items[0]["due_time"] is None and "20:00 · " not in path.read_text(encoding="utf-8")
        assert invoke([fresh])[0]["due_file_status"] == "unchanged"
    else:
        data, _ = invoke([fresh], [fresh])
        assert not data["due_complete"] and path.read_text(encoding="utf-8") == prior


@pytest.mark.parametrize(
    ("title", "original", "withdrawal", "new_date"),
    [
        (
            "期末考试",
            "期末考试将于12月27日举行",
            "原定12月27日的期末考试取消",
            "，改为12月28日举行",
        ),
        (
            "Final Exam",
            "The final exam is on December 27",
            "The final exam scheduled for December 27 has been cancelled",
            " and will now take place on December 28",
        ),
    ],
    ids=["cn", "en"],
)
@pytest.mark.parametrize("rescheduled", [True, False], ids=["moved", "cancelled"])
def test_exam_withdrawal_and_replacement(
    recheck_scan, courses, fixed_scan_day, title, original, withdrawal, new_date, rescheduled
):
    """撤回原场次后只保留新公告。另一门课同名同日的考试及勾选不能受影响。"""
    invoke, path, _ = recheck_scan
    course, other = courses
    old = dict(
        posted_to=course.title, title=title, body_markdown=original, posted_on="December 10, 2026"
    )
    sibling = dict(old, posted_to=other.title)
    _, initial = invoke([old, sibling])
    assert {i["course_id"] for i in initial} == {course.bb_id, other.bb_id}
    assert all(i["kind"] == "exam" and i["due_date"] == "2026-12-27" for i in initial)
    rows = [s for s in path.read_text(encoding="utf-8").splitlines() if s.startswith("- [ ] ")]
    _mark(path, next(i for i, s in enumerate(rows) if other.code in s))
    [checked] = _checked(path)
    with path.open("a", encoding="utf-8") as f:
        f.write("\n个人笔记\n")

    text = withdrawal + (new_date if rescheduled else "")
    update = dict(old, body_markdown=text, posted_on="December 11, 2026")
    data, items = invoke([update, sibling])
    assert data["due_complete"] and data["due_file_status"] == "written"
    first, second = data["due_coverage"]
    assert not first["announcement_rechecks"] and "event_changes" not in second
    [change] = first["event_changes"]
    assert change["kind"] == "exam" and change["title"] == title
    assert change["cancelled"] is not rescheduled
    assert change["old_date"] == "2026-12-27"
    assert change["new_date"] == ("2026-12-28" if rescheduled else None)
    assert text in change["text"]
    assert [i["due_date"] for i in items if i["course_id"] == course.bb_id] == (
        ["2026-12-28"] if rescheduled else []
    )
    assert [i for i in items if i["course_id"] == other.bb_id] == [
        i for i in initial if i["course_id"] == other.bb_id
    ]
    saved = path.read_text(encoding="utf-8")
    assert _checked(path) == [checked] and "个人笔记" in saved and text in saved
    assert "2026-12-27 → " + ("2026-12-28" if rescheduled else "已取消") in saved
    assert "- [ ] **2026-12-27**" not in saved
    assert ("- [ ] **2026-12-28**" in saved) == rescheduled

    before = file_snapshot(path)
    repeated, unchanged = invoke([update, sibling])
    assert repeated["due_file_status"] == "unchanged" and unchanged == items
    assert repeated["due_coverage"][0]["event_changes"] == [change]
    assert file_snapshot(path) == before
