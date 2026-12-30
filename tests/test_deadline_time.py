"""核对截止日期、时刻、跨年区间和多来源合并时的冲突。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from bb_sync.blackboard import deadlines, scraper
from bb_sync.blackboard.models import (
    ContentEntry,
    ContentScan,
    Course,
    DeadlineEvidence,
    DueItem,
)
from bb_sync.blackboard.scraper import (
    body_evidence,
    parse_announcement_due_items,
    parse_due_entries,
)
from bb_sync.core import service
from bb_sync.core.content_tasks import parse_content_tasks
from bb_sync.core.deadline_time import (
    MISSING_DATE,
    extract_time,
    extract_times,
    has_unparsed_clock,
    resolve_deadline,
)
from bb_sync.core.due import build_due_markdown, merge_due_items, merge_grade_deadlines
from conftest import native_assignment

# 中英文时刻与疑似无效时刻


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ("8pm", "20:00"),
        ("8 PM", "20:00"),
        ("8 p.m.", "20:00"),
        ("8:00pm", "20:00"),
        ("12 AM", "00:00"),
        ("12pm", "12:00"),
        ("8am", "08:00"),
        ("晚上8点", "20:00"),
        ("晚 8 点整", "20:00"),
        ("上午8点半", "08:30"),
        ("下午3点一刻", "15:15"),
        ("晚上8点三刻", "20:45"),
        ("下午 5 时 30 分", "17:30"),
        ("20点", "20:00"),
        ("晚上8点05分", "20:05"),
        ("23时59分59秒", "23:59:59"),
    ],
)
def test_hour_only_and_chinese_clocks(clock, expected):
    text = f"请于2026年12月27日{clock}前提交"
    assert extract_times(text) == (expected,)
    assert not has_unparsed_clock(text)


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-08 (UTC+08:00)",
        "12/08/26 GMT -05:00",
        "December 8, 2026 (UTC+8)",
        "12月8日，逾期24小时扣分",
        "12月8日，逾期 8 小时内不扣分",
    ],
)
def test_dates_offsets_and_durations_are_not_clocks(text):
    assert not extract_times(text) and not has_unparsed_clock(text)


@pytest.mark.parametrize(
    "token",
    [
        "13pm",
        "8点",
        "晚上8点65分",
        "晚上8点三十分",
        "晚上八点",
        "晚上12点",
        "上午13点",
        "上午8 PM",
        "25:70",
        "8:60pm",
        "Dec 8 PM",
        "2026-12-08 PM",
        "12/27/08 PM",
    ],
)
def test_bad_clock_cannot_be_hidden_by_another_time(token):
    text = f"23:59 / {token}"
    assert extract_times(text) == ("23:59",)
    assert has_unparsed_clock(text)


def test_adjacent_clocks_do_not_look_like_a_slash_date():
    assert extract_times("08:00/8pm") == ("08:00", "20:00")
    assert extract_times("2026-12-27T23:59:00.000-08:00") == ("23:59:00",)


def _parse_clock(source: str, body: str):
    course = Course("_1_1", "CSC5010")
    day = date(2026, 12, 27)
    if source == "content":
        [item] = parse_content_tasks(
            [replace(native_assignment(course), body_text=body)], course, today=day
        )
    else:
        notice = {"title": "Assignment 1", "body": body}
        [item] = scraper.parse_announcement_due_items([notice], course, today=day)
    assert item.due_date == day and resolve_deadline(item) == item
    return item


@pytest.mark.parametrize("source", ["content", "announcement"])
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("12月27日上午8点开放提交，晚上8点截止。", "20:00"),
        ("12月27日上午8点开放提交，晚上8点半截止。", "20:30"),
        ("12月27日上午8点开放提交，截止时间晚上8点。", "20:00"),
        ("Due December 26 at 8pm, now due December 27.", ""),
        ("Due December 26 at 8点, now due December 27 at 9 PM.", "21:00"),
        ("Submission opens at 8am on December 27 and closes at 8pm.", "20:00"),
        ("Submission opens December 26 at 8am and closes December 27.", ""),
        ("作业截止日期由12月26日晚上8点调整至12月27日。", ""),
        ("请于12月27日晚上8点前提交。", "20:00"),
    ],
)
def test_clock_is_scoped_to_selected_date(source, body, expected):
    item = _parse_clock(source, body)
    assert item.due_time == expected and not item.needs_review


@pytest.mark.parametrize("source", ["content", "announcement"])
@pytest.mark.parametrize("other", ["", " at 23:59"])
def test_duplicate_date_keeps_unreadable_clock(source, other):
    item = _parse_clock(source, f"Due December 27{other}.\nDue December 27 at 13pm.")
    assert item.needs_review and not item.due_time and not item.date_conflict
    assert any("13pm" in e.text for e in item.deadline_evidence)


@pytest.mark.parametrize("command", ["run", "due"])
@pytest.mark.parametrize("source", ["content", "announcement"])
@pytest.mark.parametrize("clock", ["8pm", "8 PM", "晚上8点", "13pm", "23时59分"])
def test_cli_rereads_detail_for_missing_or_conflicting_clock(
    cli, previous, courses, native_deadlines, monkeypatch, command, source, clock
):
    _, detail = native_deadlines
    course = courses[0]
    body = f"Deadline: December 27, 2026 at {clock}."
    if source == "content":
        entry = replace(native_assignment(course), body_text=body)
        monkeypatch.setattr(
            service.content,
            "scan_content_tree",
            lambda p, c, **kw: ContentScan(entries=[entry] if c == course else [], pages=1),
        )
    else:
        notice = {"posted_to": course.code, "title": "Assignment 1", "body": body}
        monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda p: [notice])
    grade = deadlines._evidence("grades", "Due: Dec 27, 2026 23:59", "")
    monkeypatch.setattr(
        deadlines,
        "read_grade_deadlines",
        lambda p, c: [("Assignment 1", grade)] if c == course else [],
    )
    conflict = clock in ("8pm", "8 PM", "晚上8点")
    if conflict:
        detail.return_value = deadlines._evidence("detail", "Dec 27, 2026 20:00", "")

    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [item] = data["items" if command == "due" else "due_items"]
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and item["due_date"] == "2026-12-27"
    assert item["date_conflict"] is conflict
    if clock == "23时59分":
        assert coverage["columns_used"] == 1 and not detail.called
        assert item["due_time"] == "23:59" and not item["needs_review"]
        return
    assert detail.call_count == coverage["detail_pages"] == 1 and coverage["columns_used"] == 0
    assert item["needs_review"] and item["due_time"] is None
    by_source = {e["source"]: e["time"] for e in item["deadline_evidence"]}
    assert by_source["columns"] == by_source["grades"] == "23:59"
    assert by_source[source] == ("20:00" if conflict else None)
    markdown = previous.read_text(encoding="utf-8")
    assert clock in markdown
    if conflict:
        assert by_source["detail"] == "20:00"
        for text in (markdown, result.stderr):
            assert "截止时间冲突" in text and "20:00" in text and "23:59" in text
    else:
        assert any("时刻格式未识别" in r for r in item["review_reasons"])


# 正午与跨日歧义


@pytest.mark.parametrize(
    "text",
    [
        "Deadline: December 27 at noon.",
        "by 12 noon on December 27",
        "Dec 27, 12NOON (UTC+08:00)",
        "12:00 noon",
        "midday",
        "12月27日正午前提交",
        "12月27日中午截止",
        "12月27日中午十二点整",
        "12月27日正午12点",
    ],
)
def test_explicit_noon(text):
    assert extract_time(text) == "12:00"
    assert not has_unparsed_clock(text)


@pytest.mark.parametrize(
    ("text", "time"),
    [
        ("12月27日中午12:30", "12:30"),
        ("12月27日正午 12：30", "12:30"),
        ("中午12点半", "12:30"),
        ("正午 十二点半", "12:30"),
        ("中午 十二点一刻", "12:15"),
        ("中午 1 点", "13:00"),
        ("12:00:00 noon", "12:00:00"),
    ],
)
def test_clock_with_period_stays_single(text, time):
    assert extract_times(text) == (time,)
    assert not has_unparsed_clock(text)


@pytest.mark.parametrize(
    "text",
    [
        "December 12 in the afternoon",
        "December 12, 2026",
        "noonish",
        "noon.pdf",
        "https://example.edu/noon",
        "中午十二点三十分",
        "正午12:63",
        "中午  十二点三十分",
        "https://example.edu/midnight",
        "正午 1 点",
        "正午 12 AM",
    ],
)
def test_not_noon(text):
    assert not extract_times(text)


@pytest.mark.parametrize(
    "text", ["at midnight", "12 midnight", "午夜", "午夜12点", "中午十二点三十分"]
)
def test_uncertain_clock_blocks_other_source(text):
    assert has_unparsed_clock(text) and not extract_time(text)
    [item] = parse_due_entries(
        [
            {"title": "Report", "due_text": f"Due 12/27/26 {text}"},
            {"title": "Report", "due_text": "Due 12/27/26 23:59"},
        ],
        Course("_1_1", "TST1001"),
    )
    assert item.needs_review and not item.due_time and not item.date_conflict


def test_noon_competes_with_another_deadline():
    assert extract_times("23:59/noon") == ("23:59", "12:00")
    text = "Due 12/27/26 at noon / 23:59"
    assert extract_times(text) == ("12:00", "23:59") and not extract_time(text)
    [item] = parse_due_entries([{"title": "Report", "due_text": text}], Course("_1_1", "TST1001"))
    assert item.date_conflict and item.needs_review and not item.due_time
    assert {e.time for e in item.deadline_evidence} == {"12:00", "23:59"}


# 交付区间、学期与跨年

_AUTUMN = "AAA1001: Writing (2026-27 Term 1)"
_SCANS = (date(2026, 12, 25), date(2027, 1, 1))


def _task(course: Course, body: str, today: date):
    entry = ContentEntry(course.bb_id, "_22_1", "Assignment 1", body, "")
    [item] = parse_content_tasks([entry], course, today=today)
    return item


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ("晚11:59", "23:59"),
        ("晚上 11：59", "23:59"),
        ("晚 7:30:00", "19:30:00"),
        ("晚23:59", "23:59"),
        ("最晚11:59", "11:59"),
        ("11:59 p.m.", "23:59"),
        ("12:00 AM", "00:00"),
        ("12:00 PM", "12:00"),
    ],
)
def test_evening_and_twelve_hour_clocks_in_both_sources(clock, expected):
    course = Course("_11_1", _AUTUMN)
    body = f"请于2026年12月27日{clock}前提交"
    notice = {"title": "Assignment 1", "body": body}
    [raw] = parse_announcement_due_items([notice], course, today=_SCANS[0])
    for task in (resolve_deadline(raw), _task(course, body, _SCANS[0])):
        assert task.due_date == date(2026, 12, 27)
        assert task.due_time == expected
        assert task.deadline_evidence[0].time == expected


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        (
            _AUTUMN,
            "纸质版提交的时间是第13周课堂上（即12月10-11日课堂上）",
            (date(2026, 12, 10), date(2026, 12, 11)),
        ),
        ("AAA1001", "请于12月10日至11日提交", (date(2026, 12, 10), date(2026, 12, 11))),
        (_AUTUMN, "截止时间为1月2-3日", (date(2027, 1, 2), date(2027, 1, 3))),
        ("AAA1001: Writing_2026", "截止时间为1月2-3日", (date(2026, 1, 2), date(2026, 1, 3))),
        (
            "AAA1001 (2025/2026 Term 2)",
            "Submit on March 2–3",
            (date(2026, 3, 2), date(2026, 3, 3)),
        ),
        ("AAA1001", "Submit on Dec. 30 – Jan. 2", (date(2026, 12, 30), date(2027, 1, 2))),
        (_AUTUMN, "提交时间为12月30日至1月2日", (date(2026, 12, 30), date(2027, 1, 2))),
    ],
)
def test_yearless_windows_stay_visible_across_new_year(title, body, expected):
    course = Course("_11_1", title)
    for today in _SCANS:
        task = _task(course, body, today)
        assert task.due_window == expected and task.due_date is None
        assert task.needs_review and task.year_unverified
        assert "年份" in "".join(task.review_reasons) and "个人" in "".join(task.review_reasons)
        assert task.as_dict()["due_window"] == {
            "start": expected[0].isoformat(),
            "end": expected[1].isoformat(),
            "year_inferred": True,
        }
        assert "年份为推断" in build_due_markdown([course], [task], today=today)
        assert task.content_due_text == body


@pytest.mark.parametrize(
    "body",
    [
        "请于2026年12月30日到1月2日提交",
        "请于12月30日到2027年1月2日提交",
        "请于2026年12月30日至2027年1月2日提交",
        "Submit on December 30 to January 2, 2027",
        "Submit on December 30, 2026 to January 2, 2027",
    ],
)
def test_explicit_range_year_beats_course_and_scan(body):
    course = Course("_11_1", "AAA1001 (2024-25 Term 1)")
    task = _task(course, body, date(2028, 1, 1))
    assert task.due_window == (date(2026, 12, 30), date(2027, 1, 2))
    assert task.due_date is None and task.needs_review and not task.year_unverified
    assert task.as_dict()["due_window"] == {"start": "2026-12-30", "end": "2027-01-02"}
    assert not any("年份" in reason for reason in task.review_reasons)


@pytest.mark.parametrize("body", ["请于12月31-30日提交", "请于2026年12月30日至2026年1月2日提交"])
def test_reversed_windows_do_not_create_deadlines(body):
    task = _task(Course("_11_1", _AUTUMN), body, _SCANS[0])
    assert task.needs_review and not task.due_date and not task.due_window
    assert task.content_due_text == body


# 截止分句、延期与截止依据

_COURSE = Course("_1_1", "AAA1001")
_TODAY = date(2026, 12, 25)


@pytest.mark.parametrize(
    ("stage", "number"),
    [("I", 1), ("II", 2), ("III", 3), ("- Part 1", 1), ("– Part 2", 2), ("— Part 3", 3)],
)
def test_project_part_deadline_matches_numbered_content(stage, number):
    stage = stage if "Part" in stage else "Part " + stage
    title = f"AAA1001 Final Project {stage} Released"
    notice = {
        "title": title,
        "posted_on": "October 22, 2026",
        "body_markdown": (
            "Read the instructions first.\n"
            "Only **one team member needs to submit the ZIP** (report, project code, "
            "and logs) by **23:59 on Friday, 27 November 2026**."
        ),
    }
    [item] = parse_announcement_due_items([notice], _COURSE, today=_TODAY)
    assert item.title == f"Final Project - Part {number}"
    assert item.kind == "assignment" and item.due_date == date(2026, 11, 27)
    assert item.sources == ("announcement",) and title in item.evidence
    [stamp] = item.deadline_evidence
    assert stamp.source == "announcement" and stamp.day == item.due_date
    assert stamp.time == "23:59" and "27 November 2026" in stamp.text


def test_deadline_retention_applies_only_to_past_events():
    entries = [
        {
            "title": f"Homework {i} Released - Due October {i}",
            "posted_on": "September 20, 2026",
            "body_markdown": f"Homework {i} is available. The deadline is October {i}, 2026, at 23:59.",
        }
        for i in (1, 2, 3)
    ]
    entries += [
        {"title": "Quiz on October 3, 2026"},
        {"title": "Final Exam on October 10, 2026"},
        {"title": "Quiz on December 18, 2026"},
    ]
    items = parse_announcement_due_items(entries, _COURSE, today=_TODAY)
    assert [(item.title, item.due_date) for item in items] == [
        ("Homework 1", date(2026, 10, 1)),
        ("Homework 2", date(2026, 10, 2)),
        ("Homework 3", date(2026, 10, 3)),
        ("Quiz on December 18, 2026", date(2026, 12, 18)),
    ]
    for item in items[:3]:
        [stamp] = item.deadline_evidence
        assert stamp.time == "23:59"


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Project Part I: Workstation Booking", "Tentative deadline: November 24 at 19:00."),
        ("Tutorial: Final Project Part II", "Deadline to reserve a seat is December 5."),
        ("Project Part III", "The team registration deadline is December 7."),
        ("Final Project Part 3 released", "Please submit equipment requests by December 13."),
        ("Final Project Part 3", "Due to the holidays, there is no class on December 27."),
        ("Project Part II", "Download materials from the site on December 26."),
        ("Correction: CTE submission deadline", "Due to the final exam on December 26, vote now."),
        (
            "Tutorial: Assignment 1",
            "Reserve a seat for the tutorial. Deadline to book: December 5.",
        ),
        ("Assignment 1", "Deadline to reserve a seat for the tutorial is December 5."),
        ("Assignment 1", "The tutorial sign-up deadline is December 5."),
        ("Assignment 1", "Tutorial slot requests are due December 5."),
        ("Assignment 1", "Please submit your teaching evaluation by December 5."),
        ("Assignment 1", "请于12月5日前提交设备申请。"),
        ("Assignment 1", "评教截止12月5日。"),
        ("Assignment 1: Tutorial registration", "Deadline: December 5."),
        ("Assignment 1", "For tutorial registration, please submit your form by December 5."),
        ("Assignment 1", "Equipment reservation\nDeadline: December 5."),
        ("Assignment 1", "请先报名，12月5日前提交申请表。"),
    ],
)
def test_non_assignment_dates_ignored(title, body):
    notice = {"title": title, "body_markdown": body}
    assert not parse_announcement_due_items([notice], _COURSE, today=_TODAY)


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Assignment 1", "Assignment 1 is due during the tutorial on December 27, 2026."),
        ("Tutorial: Assignment 1", "Deadline: December 27, 2026."),
        ("Tutorial", "Please submit Assignment 1 during the tutorial on December 27."),
        ("Tutorial: Assignment 1 due December 27", ""),
        ("Assignment 1", "Please submit your book report during the tutorial on December 27."),
        (
            "Tutorial: Assignment 1",
            "Please submit it by December 27. Register for the tutorial by December 20.",
        ),
    ],
)
def test_tutorial_can_be_submission_context(title, body):
    [item] = parse_announcement_due_items([{"title": title, "body": body}], _COURSE, today=_TODAY)
    assert (item.title, item.due_date) == ("Assignment 1", date(2026, 12, 27))


@pytest.mark.parametrize(
    "body",
    [
        "Assignment 1 due Dec. 27, 2026 at 23:59. Registration deadline: Dec. 20 at 10:00.",
        "Registration deadline: Dec. 20 at 10:00; submit the report by Dec. 27 at 23:59.",
        "Equipment requests are due December 20 at 10:00 and Assignment 1 is due December 27 at 23:59.",
        "Please submit Assignment 1 by Dec. 27 at 23:59, and register by Dec. 20 at 10:00.",
        "辅导课报名截止12月20日 10:00，作业请于12月27日 23:59前提交。",
        "请先报名，12月20日 10:00前提交申请表。作业请于12月27日 23:59前提交。",
        "To register, submit your form by December 20 at 10:00. The assignment is due December 27 at 23:59.",
        "作业截止12月27日 23:59。请于12月20日 10:00前提交评教。",
        "Tutorial registration deadline is December 20, 2026 at 10:00, and Assignment 1 is due December 27, 2026 at 23:59.",
        "Please submit equipment requests by Dec. 20, 2026 at 10:00 and submit your report and code by Dec. 27, 2026, at 23:59.",
        "Assignment 1 is due Dec. 27, 2026 at 23:59, while the deadline to reserve a seat is Dec. 20, 2026 at 10:00.",
        "Tutorial registration closes Dec. 20 at 10:00. The submission deadline is Dec. 27 at 23:59.",
    ],
)
def test_announcement_keeps_only_assignment_clause(body):
    notice = {"title": "Assignment 1", "body": body}
    [item] = parse_announcement_due_items([notice], _COURSE, today=_TODAY)
    assert (item.title, item.due_date) == ("Assignment 1", date(2026, 12, 27))
    [stamp] = item.deadline_evidence
    assert stamp.time == "23:59" and "10:00" not in stamp.text


def test_same_day_multiple_notices_preserve_distinct_times_and_redact_links():
    notices = [
        {
            "title": f"HW2 {label}",
            "body": f"Submit [here](https://example.invalid/?token=secret) by June 2 at {time}.",
        }
        for label, time in [("release", "8:00 PM"), ("correction", "11:59 PM")]
    ]
    [item] = parse_announcement_due_items([*notices, notices[0]], _COURSE, today=_TODAY)
    assert [s.time for s in item.deadline_evidence] == ["20:00", "23:59"]
    assert "secret" not in str(item.as_dict())


def test_date_in_long_notice_and_rescheduled_deadline():
    entry = {
        "title": "Assignment 3 update",
        "body": ("Background. " * 40) + "Deadline extended from March 15 to March 17 at 20:00.",
    }
    [item] = parse_announcement_due_items([entry], _COURSE, today=_TODAY)
    assert item.due_date == date(2026, 3, 17)
    [stamp] = item.deadline_evidence
    assert len(stamp.text) <= 320 and "March 17" in stamp.text and stamp.time == "20:00"


def test_notice_with_several_assignments_and_changed_due_date():
    entry = {
        "title": "Scheduling",
        "body_markdown": "Homework 1 originally due December 26, 2026 is now due December 28, 2026. Homework 2 due December 29, 2026.",
    }
    rows = parse_announcement_due_items([entry], _COURSE, today=_TODAY)
    assert [(x.title, x.due_date) for x in rows] == [
        ("Homework 1", date(2026, 12, 28)),
        ("Homework 2", date(2026, 12, 29)),
    ]


@pytest.mark.parametrize(
    ("body", "day", "clock"),
    [
        ("Due date moved from December 26 at 12:00 to December 27.", 27, ""),
        ("Originally due December 26 at 11:00, now due December 27 at 17:00.", 27, "17:00"),
        ("Deadline extended from 12:00 Dec. 26 until 3:00 PM Dec. 27, 2026.", 27, "15:00"),
        ("Submission opens December 26 and closes December 28 at 23:59.", 28, "23:59"),
        ("Submission opens Dec. 26 at 08:00 and closes at 21:00 on Dec. 28.", 28, "21:00"),
        ("Submission opens December 26 at 08:00 and closes at 22:00.", 26, "22:00"),
        ("Due December 26 at 12:00 moved to 13:00.", 26, "13:00"),
        ("Due on December 27. Office hours start at 10:00.", 27, ""),
        ("Deadline: Dec 27 2026 11:59 PM (UTC+08:00).", 27, "23:59"),
        ("The deadline is 12:15 December 27, 2026.", 27, "12:15"),
        ("Deadline:27 December 2026 at 12:15.", 27, "12:15"),
        ("作业截止日期由12月26日下午5:00调整至12月27日。", 27, ""),
        ("12月26日下午5:00开放提交，12月27日晚上11:59截止。", 27, "23:59"),
        ("请于12月27日上午12:05前提交。", 27, "00:05"),
    ],
)
def test_assignment_clock_belongs_to_selected_deadline(body, day, clock):
    notice = {"title": "Assignment 1", "body": body}
    [item] = parse_announcement_due_items([notice], _COURSE, today=_TODAY)
    [stamp] = item.deadline_evidence
    assert stamp.day == item.due_date == date(2026, 12, day)
    assert stamp.time == clock and stamp.text == body
    assert resolve_deadline(item).due_time == clock


def test_opening_only_is_not_a_submission_deadline():
    notice = {"title": "Assignment 1", "body": "Submission opens on December 26 at 12:00."}
    assert not parse_announcement_due_items([notice], _COURSE, today=_TODAY)


def test_multiple_possible_clocks_preserve_source_without_claiming_one():
    body = "Due December 27 either at 12:00 or 18:00 depending on your group."
    [item] = parse_announcement_due_items([{"title": "HW1", "body": body}], _COURSE, today=_TODAY)
    item = resolve_deadline(item)
    assert not item.due_time and item.needs_review
    assert [(s.time, s.text) for s in item.deadline_evidence] == [("12:00", body), ("18:00", body)]


@pytest.mark.parametrize(
    "raw",
    ["December 18 (Friday), 2026", "18 Dec. (Fri.) 2026", "2026-12-18", "2026/12/18"],
)
def test_explicit_year_survives_new_year(raw):
    notice = {"title": "Assignment 1", "body": f"Due by: 23:59, {raw}"}
    for reference in (_TODAY, date(2027, 1, 1)):
        [item] = parse_announcement_due_items([notice], _COURSE, today=reference)
        [stamp] = item.deadline_evidence
        assert not stamp.year_inferred and stamp.day == date(2026, 12, 18)
        assert stamp.time == "23:59"


def test_undated_notice_uses_posting_year_or_flags_inference():
    notice = {"title": "Assignment 1", "body": "Deadline: October 23rd."}
    for posted, inferred in [("October 1, 2026", False), ("", True)]:
        [item] = parse_announcement_due_items(
            [dict(notice, posted_on=posted)], _COURSE, today=date(2027, 1, 1)
        )
        [stamp] = item.deadline_evidence
        assert stamp.day == date(2026, 10, 23) and stamp.year_inferred == inferred


def test_repeated_time_prefers_explicit_year():
    notice = {
        "title": "Assignment 1 due December 27 at 12:00",
        "body": "Deadline: December 27, 2026 at 12:00.",
    }
    [item] = parse_announcement_due_items([notice], _COURSE, today=_TODAY)
    [stamp] = item.deadline_evidence
    assert not stamp.year_inferred and stamp.text == notice["body"]


@pytest.mark.parametrize(
    "body",
    [
        "Due date moved from December 26 at 12:00 to December 27, lecture at 15:00.",
        "Submission opens December 26 at 11:00. Please submit on December 27.",
        "Deadline:\nDecember 27, 2026.",
    ],
)
def test_new_deadline_does_not_inherit_other_clocks(body):
    [notice] = parse_announcement_due_items(
        [{"title": "HW 1", "body": body}], _COURSE, today=_TODAY
    )
    item = resolve_deadline(notice)
    assert item.due_date == date(2026, 12, 27) and not item.due_time


def test_postponed_without_a_replacement_date_requires_review():
    text = "Due date moved from December 26 at 12:00 to TBD."
    [raw] = parse_announcement_due_items([{"title": "HW 1", "body": text}], _COURSE, today=_TODAY)
    item = resolve_deadline(raw)
    assert item.needs_review and item.due_date is None and not item.due_time
    assert item.deadline_evidence[0].text == text


@pytest.mark.parametrize("separator", [", ", ". ", " and "])
def test_two_deliveries_in_one_announcement(separator):
    text = f"Submit report by Dec 27 at 12:00{separator}submit slides by Dec 27 at 17:00."
    [raw] = parse_announcement_due_items([{"title": "HW 1", "body": text}], _COURSE, today=_TODAY)
    item = resolve_deadline(raw)
    assert item.needs_review and item.date_conflict and not item.due_time
    assert [e.time for e in item.deadline_evidence] == ["12:00", "17:00"]


@pytest.mark.parametrize(
    ("title", "first", "second"),
    [
        ("Quiz Reminder", "Quiz 1", "Quiz 2"),
        ("Reminder", "Quiz #1", "Quiz #2"),
        ("Quiz", "Quiz-1", "Quiz-2"),
        ("考试安排", "第1次考试", "第2次考试"),
        ("课堂通知", "小测1", "小测2"),
        ("Exam Schedule", "Exam 1", "Exam 2"),
    ],
)
def test_same_title_same_date_different_event_numbers_in_body(title, first, second):
    notices = [
        {"title": title, "body": f"{term} on December 27, 2026."} for term in (first, second)
    ]
    events = parse_announcement_due_items([*notices, notices[0]], _COURSE, today=_TODAY)
    assert len(events) == 2
    assert first in events[0].title and second in events[1].title
    assert all(t.due_date == date(2026, 12, 27) for t in events)


@pytest.mark.parametrize(
    "body", ["Quiz 27 December 2026", "Quiz 12/27/26", "Quiz 10:30 on December 27, 2026"]
)
def test_date_and_clock_are_not_quiz_numbers(body):
    [event] = parse_announcement_due_items(
        [{"title": "Quiz Reminder", "body": body}], _COURSE, today=_TODAY
    )
    assert event.title == "Quiz Reminder"


def test_shared_exam_keyword_does_not_merge_differently_titled_notices():
    titles = ["Important Final Exam Information", "Final Exam Reminder and Seating List"]
    notices = [{"title": title, "body": "Date: December 27, 2026."} for title in titles]
    items = parse_announcement_due_items([*notices, notices[0]], _COURSE, today=_TODAY)
    assert [t.title for t in items] == titles


@pytest.mark.parametrize(
    "body",
    [
        "Quiz 1 on December 27, 2026.\nQuiz 2 on December 27, 2026.",
        "Quiz 1 and Quiz 2 will be held on December 27, 2026.",
    ],
)
def test_separate_numbered_events_on_one_day_inside_one_notice(body):
    notice = {"title": "Quiz Reminder", "body": body}
    events = parse_announcement_due_items([notice, notice], _COURSE, today=_TODAY)
    assert [e.title for e in events] == ["Quiz Reminder · Quiz 1", "Quiz Reminder · Quiz 2"]
    assert all(e.due_date == date(2026, 12, 27) for e in events)


def test_do_not_split_mentions_of_old_quizzes():
    notice = {"title": "Quiz 2", "body": "Review Quiz 1 before Quiz 2 on December 27, 2026."}
    [event] = parse_announcement_due_items([notice], _COURSE, today=_TODAY)
    assert event.title == "Quiz 2"


def _read_deadline(source: str, body: str) -> DueItem:
    """两种来源共用同一段作业要求，检查解析入口最终保留的证据。"""
    title = "Assignment 1"
    if source == "content":
        entry = ContentEntry(_COURSE.bb_id, "_2_1", title, body, "https://example.invalid/")
        [item] = parse_content_tasks([entry], _COURSE, today=_TODAY)
    else:
        notice = {"title": title, "body": body}
        [item] = parse_announcement_due_items([notice], _COURSE, today=_TODAY)
        item = resolve_deadline(item)
    assert all(e.source == source for e in item.deadline_evidence)
    return item


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize(
    "suffix",
    [
        ". The deadline for Assignment 1 will not be extended to December 29, 2026.",
        ". Assignment 1 will not be extended to December 29 at 18:00.",
        ". The deadline has not been moved to December 29 at 18:00.",
        ". We will not extend the deadline for Assignment 1 to December 29.",
        " despite the lecture being moved to December 29 at 18:00.",
        "并不会延期至12月29日18:00。",
        " and will not be extended to December 29 at 18:00.",
        ". The deadline may be extended to December 29 at 18:00.",
        " even though the lecture on Assignment 1 has been moved to December 29 at 18:00.",
        " because the tutorial has moved to December 29 at 18:00.",
        ". Feedback on your submission will be available on December 29 at 8pm.",
        " and feedback on your submission will be published on December 29 at 8pm.",
        "。作业截止时间不会延期至12月29日18:00。",
        "，不延期至12月29日18:00。",
        "，但当天的讲座改至12月29日18:00。",
        "。作业提交反馈将于12月29日20:00公布。",
    ],
)
def test_unrelated_or_unconfirmed_change_keeps_deadline(source, suffix):
    original = "Assignment 1 is due December 27, 2026 at 17:00"
    item = _read_deadline(source, original + suffix)
    assert (item.due_date, item.due_time) == (date(2026, 12, 27), "17:00")
    assert not item.date_conflict and not item.needs_review
    [stamp] = item.deadline_evidence
    assert "17:00" in stamp.text and (stamp.day, stamp.time) == (item.due_date, item.due_time)


@pytest.mark.parametrize(
    "text",
    [
        "The deadline for Assignment 1 will not be extended to December 29, 2026.",
        "Feedback on your submission will be available on December 29 at 8pm.",
        "We will release feedback on your submission on December 29.",
        "作业提交反馈将于12月29日20:00公布。",
    ],
)
def test_non_deadline_date_does_not_create_a_task(text):
    notice = {"title": "Assignment 1", "body": text}
    assert not parse_announcement_due_items([notice], _COURSE, today=_TODAY)
    entry = ContentEntry(_COURSE.bb_id, "_2_1", "Assignment 1", text, "https://example.invalid/")
    assert not parse_content_tasks([entry], _COURSE, today=_TODAY)
    [native] = parse_content_tasks(
        [replace(entry, icon_alt="Veriguide Assignment")], _COURSE, today=_TODAY
    )
    assert native.due_date is None and native.needs_review


def test_no_extension_does_not_remove_a_submission_without_a_date():
    text = "Please submit your report as the deadline will not be extended to December 29."
    entry = ContentEntry(_COURSE.bb_id, "_2_1", "Assignment 1", text, "https://example.invalid/")
    [item] = parse_content_tasks([entry], _COURSE, today=_TODAY)
    assert item.needs_review and item.due_date is None and not item.due_time


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize(
    "body",
    [
        "Assignment 1 due December 27 at 17:00. This has now been moved to December 29 at 18:00.",
        "Assignment 1 due December 27 at 17:00. The deadline has been extended to December 29 at 18:00. It will not be extended to December 30.",
        "Feedback on your submission will be available December 27. Assignment 1 is due December 29 at 18:00.",
        "Please submit your peer feedback by December 29 at 18:00.",
        "Feedback on your submission will be available on December 30. Due December 29 at 18:00.",
        "Due December 29 at 18:00. The deadline will not be extended to December 30.",
        "Your feedback on your submission will be due December 29 at 18:00.",
    ],
)
def test_valid_change_or_feedback_delivery_keeps_its_own_date(source, body):
    item = _read_deadline(source, body)
    assert not item.needs_review and not item.date_conflict
    [stamp] = item.deadline_evidence
    assert stamp.day == date(2026, 12, 29) and stamp.time == "18:00" and "29" in stamp.text


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize(
    ("body", "clock"),
    [
        (
            "Due date: December 27, 2026. The lecture has been moved to December 29, 2026 at 18:00.",
            "",
        ),
        ("Due December 27 at 17:00, and the lecture is moved to December 29 at 18:00.", "17:00"),
        ("12月27日12:00前提交报告。上课时间调整至12月29日18:00。", "12:00"),
        ("课后答疑延长至12月29日18:00，作业截止时间为12月27日。", ""),
        (
            "Submission opens December 26, 2026 at 12:00. Closes December 27, 2026 at 20:00.",
            "20:00",
        ),
        ("12月26日12:00开放提交。12月27日20:00关闭。", "20:00"),
        ("Submission opens December 26 at 12:00. Closes on Sunday, December 27 at 20:00.", "20:00"),
        (
            "Submission opens December 26 at 12:00 and closes on Sunday, December 27 at 20:00.",
            "20:00",
        ),
        ("Due December 26, 2026 at 15:00. Extended to December 27, 2026 at 18:00.", "18:00"),
        ("Due December 26 at 15:00.\nThe deadline has been extended to December 27.", ""),
        ("作业截止12月26日15:00。现延期至12月27日18:00。", "18:00"),
        ("Due December 26 at 12:00. This has been extended to December 27 at 18:00.", "18:00"),
        (
            "Assignment 1 due December 27 at 12:00. Lecture on Assignment 1 has moved to December 28 at 18:00.",
            "12:00",
        ),
        ("请于12月27日12:00前提交。改至18:00。", "18:00"),
    ],
)
def test_date_change_and_closing_belong_to_the_submission(source, body, clock):
    task = _read_deadline(source, body)
    assert task.due_date == date(2026, 12, 27) and task.due_time == clock
    assert not task.needs_review
    [stamp] = task.deadline_evidence
    assert stamp.day == task.due_date and stamp.time == clock and "27" in stamp.text


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize(
    "body",
    [
        "Due date moved from December 27 at 12:00 to TBD.",
        "Due December 27 at 12:00. Extended to TBD.",
        "Due date moved from December 27 at 12:00 to TBD. Office hours at 18:00.",
        "作业截止日期由12月27日12:00改为待定。",
        "作业截止日期由12月27日12:00改为待定。答疑时间为18:00。",
    ],
)
def test_unscheduled_extension_keeps_original_as_text_only(source, body):
    task = _read_deadline(source, body)
    assert task.due_date is None and not task.due_time and task.needs_review
    [stamp] = task.deadline_evidence
    assert stamp.day is None and not stamp.time
    assert "12:00" in stamp.text and ("TBD" in stamp.text or "待定" in stamp.text)


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize(
    ("body", "report", "slides"),
    [
        (
            "请于2026年12月27日12:00前提交报告。请于2026年12月27日18:00前提交幻灯片。",
            "报告",
            "幻灯片",
        ),
        ("报告截止12月27日12:00，幻灯片截止12月27日18:00。", "报告", "幻灯片"),
        ("Report due Dec. 27 at 12:00. Slides due Dec. 27 at 18:00.", "Report", "Slides"),
        (
            "Submit the report by December 27 at 12:00 and the slides by December 27 at 18:00.",
            "report",
            "slides",
        ),
        (
            "Report due December 27 at 12:00. Slides deadline moved to December 27 at 18:00.",
            "Report",
            "Slides",
        ),
    ],
)
def test_delivery_dates_and_times_stay_with_their_own_subject(source, body, report, slides):
    task = _read_deadline(source, body)
    assert task.due_date == date(2026, 12, 27) and not task.due_time
    assert task.needs_review and task.date_conflict
    first, second = task.deadline_evidence
    assert first.time == "12:00" and report in first.text
    assert second.time == "18:00" and slides in second.text


@pytest.mark.parametrize(
    "body",
    [
        "The lecture has been moved to December 29, 2026 at 18:00.",
        "答疑时间延期至12月29日18:00。",
        "Lecture on Assignment 1 has been moved to December 28 at 18:00.",
        "Submission opens December 26 at 12:00. The office closes December 27 at 18:00.",
    ],
)
def test_unrelated_rescheduling_cannot_inherit_the_assignment_title(body):
    entry = {"title": "Assignment 1", "body": body}
    assert not parse_announcement_due_items([entry], _COURSE, today=_TODAY)


@pytest.mark.parametrize(
    "body",
    [
        "Submission opens December 26 at 12:00. The office closes at 18:00.",
        "Submission opens December 26 at 12:00, and the office closes at 18:00.",
    ],
)
def test_office_closing_time_is_not_the_submission_deadline(body):
    entry = {"title": "Assignment 1", "body": body}
    assert not parse_announcement_due_items([entry], _COURSE, today=_TODAY)
    task = _read_deadline("content", body)
    assert task.needs_review and task.due_date is None and not task.due_time


def test_number_range_survives_announcement_label_extraction():
    labels = ["Lab 1-2", "Lab 1", "Lab 12", "Assignment 3–4"]
    notices = [{"title": label, "body": "Due December 27, 2026."} for label in labels]
    assert [i.title for i in parse_announcement_due_items(notices, _COURSE, today=_TODAY)] == labels


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize(
    "body",
    [
        "报告截止时间为2026年12月27日12:00。幻灯片截止时间为2026年12月28日12:00。",
        "Report due Dec 27 at 12:00; slides due Dec 28 at 12:00.",
        "Due December 27 at 12:00 or December 28 at 12:00 depending on your group.",
    ],
)
def test_two_dates_cannot_be_collapsed_by_identical_clock(source, body):
    item = _read_deadline(source, body)
    assert item.needs_review and item.date_conflict
    assert item.due_date is None and not item.due_time
    assert [(e.day, e.time) for e in item.deadline_evidence] == [
        (date(2026, 12, 27), "12:00"),
        (date(2026, 12, 28), "12:00"),
    ]


@pytest.mark.parametrize("source", ["announcement", "content"])
def test_alternative_dates_before_submission_verb_keep_both_clocks(source):
    item = _read_deadline(source, "请于12月27日12:00或12月28日18:00前提交。")
    assert item.needs_review and item.date_conflict and item.due_date is None
    assert [(e.day, e.time) for e in item.deadline_evidence] == [
        (date(2026, 12, 27), "12:00"),
        (date(2026, 12, 28), "18:00"),
    ]


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize(
    "body",
    [
        "Report due December 26 at 12:00. The report deadline was moved to December 27 at 18:00.",
        "Due December 25. Extended to December 26. Now due December 27 at 18:00.",
        "报告截止12月26日12:00，报告截止日期调整至12月27日18:00。",
    ],
)
def test_repeated_subject_or_successive_change_replaces_original(source, body):
    item = _read_deadline(source, body)
    assert not item.needs_review
    [stamp] = item.deadline_evidence
    assert stamp.day == date(2026, 12, 27) and stamp.time == "18:00"


@pytest.mark.parametrize(
    "penalty",
    [
        "Late work after the deadline loses 30%. Work over 48 hours past the deadline gets no credit.",
        "A submission after the due date receives a penalty. Late work receives no feedback.",
    ],
)
def test_penalty_clauses_stay_with_the_announcement_deadline(penalty):
    """扣分规则重复提到截止日期，不代表另一个截止时间。"""
    body = f"The due date is December 27, 2026, at 10:00 PM. {penalty}"
    item = _read_deadline("announcement", body)
    assert item.due_date == date(2026, 12, 27) and item.due_time == "22:00"
    [stamp] = item.deadline_evidence
    assert stamp.text == body
    assert penalty in build_due_markdown([_COURSE], [item], today=_TODAY)


# 公告中的提交要求与日期归属

_DAY = date(2026, 12, 27)


def _parse_deadline_notice(body, title="Assignment 1"):
    return parse_announcement_due_items(
        [{"title": title, "body": body, "posted_on": "December 10, 2026"}],
        Course("_1_1", "CSC5001"),
        today=_DAY,
    )


@pytest.mark.parametrize(
    "body",
    [
        "Please submit Assignment 1 via the submission link posted on Blackboard by December 27 at 20:00.",
        "Please upload your work using the upload portal shared in class by December 27 at 8 PM.",
        "Your report must be submitted through the submission link published on BB by Dec. 27 at 20:00.",
        "Please submit via the submission link posted on December 10 at 10:00 by December 27 at 20:00.",
        "Please submit by December 27 at 20:00 via the submission link posted on December 10 at 10:00.",
        "Please submit your work via the submission link posted on Blackboard.\nDeadline: December 27 at 20:00.",
        "请通过老师发布的提交入口于12月27日20:00前提交作业。",
        "Deadline extension: December 27, 2026 at 20:00.",
        "Deadline extension to December 27 at 8 PM.",
        "Deadline extension: from December 23 at 5pm to December 27 at 8 PM.",
        "Please submit your report via the submission link that was posted on December 15 by December 27 at 20:00.",
        "Deadline extension:\nDecember 27 at 20:00.",
        "Due December 26 at 17:00. Deadline extension: December 27 at 20:00.",
        "Assignment 1 is due December 27\nat 20:00.",
        "Assignment 1 is due December 27,\nat 8 PM.",
        "Deadline: December 27, 2026\n20:00 (UTC+8)",
        "截止时间为12月27日\n晚上8点。",
        "Due December 27\nat 20:00.\nGrades will be released at 8 AM.",
        "Assignment 1 due December 27 at 20:00, results will be posted at 9 PM.",
        "作业截止时间为12月27日20:00，成绩将于晚上10点公布。",
        "No deadline extensions will be granted. Assignment 1 due December 27 at 8 PM.",
    ],
)
def test_explicit_student_deadline(body):
    [item] = _parse_deadline_notice(body)
    assert (item.title, item.due_date, item.due_time) == ("Assignment 1", _DAY, "20:00")
    assert not item.needs_review
    [stamp] = item.deadline_evidence
    assert stamp.time == "20:00" and "27" in stamp.text


@pytest.mark.parametrize(
    "body",
    [
        "Assignment 1 is due on December 27, and results will be posted at 8PM.",
        "Assignment 1 is due on December 27 and grades will be released at noon.",
        "Assignment 1 is due December 27, and we will publish the scores at 11:30.",
        "作业截止时间为12月27日，成绩将于中午12点发布。",
        "Deadline: December 27\nAt 20:00 we meet in the lab.",
        "Deadline: December 27\nOffice hours at 8 PM.",
        "Deadline: December 27\nResults at noon.",
        "Deadline: December 27\nThe upload link will be posted at 10:00.",
        "Deadline: December 27\nLecture\nat 8 PM.",
        "Deadline: December 27.\nAt 20:00 please check your grades.",
        "Assignment 1 is due on December 27, and feedback will be available at 8PM.",
    ],
)
def test_unrelated_clock_does_not_override_date_only(body):
    [item] = _parse_deadline_notice(body)
    assert (item.due_date, item.due_time) == (_DAY, "")
    assert not item.needs_review


@pytest.mark.parametrize(
    "body",
    [
        "Deadline: December 27 at noon.",
        "Deadline: December 27\nat noon.",
        "Deadline: December 27\n12 noon.",
        "作业截止时间为12月27日正午。",
    ],
)
def test_noon_in_context(body):
    [item] = _parse_deadline_notice(body)
    assert (item.due_date, item.due_time) == (_DAY, "12:00")
    assert not item.needs_review


@pytest.mark.parametrize("clock", ["at 25:00", "at 13pm", "at midnight", "晚上八点"])
def test_unreadable_clock_on_own_line_requires_review(clock):
    [item] = _parse_deadline_notice(f"Deadline: December 27\n{clock}")
    assert item.due_date == _DAY and not item.due_time and item.needs_review
    assert item.deadline_evidence[0].clock_unparsed


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("期末论文", "无需提交纸质版，但论文截止日期为12月27日。"),
        ("期末论文", "无需提交纸质版。论文截止日期为12月27日。"),
        ("Final Paper", "No need to submit a video, but the report is due on December 27."),
        ("Final Paper", "No need to submit a hard copy. The paper is due on December 27."),
        ("Assignment 1", "No need to submit a video, but slides are due December 27."),
        ("Assignment 1", "No need to submit a hard copy. PDF due December 27."),
    ],
)
def test_waiver_leaves_another_deliverable(title, body):
    [item] = _parse_deadline_notice(body, title)
    assert item.title == title and item.due_date == _DAY and not item.needs_review
    [stamp] = item.deadline_evidence
    assert "无需" not in stamp.text and "No need" not in stamp.text


@pytest.mark.parametrize(
    "body",
    [
        "No deadline extension: December 27, 2026.",
        "Deadline extension requests by December 27.",
        "Please request a deadline extension by December 27.",
        "Deadline extension: requests must be received by December 27.",
        "No deadline extensions after December 27.",
        "No need to submit a hard copy or a video. A video is due December 27.",
        "No need to submit Assignment 1. Assignment 1 is due December 27.",
        "无需提交期末论文，但期末论文截止日期为12月27日。",
        "Request for deadline extension: December 27.",
        "The submission link was posted on December 27.",
        "Registration deadline extension: December 27, 2026 at 20:00.",
        "Submission deadline extension request by December 27.",
        "The submission link posted on Blackboard on December 27 at noon.",
        "I will post the submission link on December 27 at noon.",
        "Please submit via the submission link posted on December 10 at 10:00.",
        "Please submit via the submission link posted on December 10. Grades will be posted at noon.",
        "No need to submit a video, but the video is due December 27.",
        "No need to submit a video or report. The report is due December 27.",
        "无需提交纸质版，纸质版截止日期为12月27日。",
        "无需提交。论文截止日期为12月27日。",
        "No need to submit this assignment. Deadline: December 27.",
        "No need to submit a hard copy. Deadline: December 27 at noon.",
        "We will upload the course materials by December 27.",
    ],
)
def test_publication_waiver_or_application_is_not_a_due_date(body):
    assert not _parse_deadline_notice(body)


@pytest.mark.parametrize("clock", ["noon", "midday", "正午"])
def test_named_clocks_count_during_page_redraw(clock):
    assert "clock" in body_evidence(f"Deadline: {clock}")


# 日期精度、来源优先级与同名条目

COURSE = Course("_1_1", "TST1001")
TASK = DueItem(
    COURSE.bb_id,
    COURSE.code,
    COURSE.title,
    "Assignment 1",
    None,
    kind="assignment",
    content_id="_11_1",
    provider="blackboard",
    sources=("content",),
    review_reasons=(MISSING_DATE,),
)
GRADE = DeadlineEvidence("grades", _DAY, "Due: Dec 27, 2026")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12:00 AM", "00:00"),
        ("11:59:59 p.m.", "23:59:59"),
        ("23：59", "23:59"),
        ("23:60", ""),
        ("23:59 to 09:00", ""),
        ("11:59 AM", "11:59"),
        ("12:00 PM", "12:00"),
        ("Dec 27, 2026", ""),
        ("下午 5:00", "17:00"),
        ("晚上 11:59", "23:59"),
        ("上午 12:05", "00:05"),
        ("凌晨12:01:23", "00:01:23"),
        ("中午12：15", "12:15"),
        ("下午 17:00", "17:00"),
        ("截止：23:59", "23:59"),
        ("Due:23:59:59", "23:59:59"),
        ("25:01:59", ""),
        ("Dec 27 2026 11:59 PM (UTC+08:00)", "23:59"),
        ("GMT -05:00", ""),
        ("2026-12-27T23:59:45+08:00", "23:59:45"),
        ("12:00-17:00", ""),
    ],
)
def test_clock(text, expected):
    assert extract_time(text) == expected


def test_precision_and_same_minute_disagreement():
    stamp = DeadlineEvidence("detail", _DAY, "Dec 27, 2026 11:59 PM", "23:59")
    explicit = DeadlineEvidence("content", _DAY, "Due Dec 27, 2026, 23:59:59", "23:59:59")
    item = resolve_deadline(TASK, GRADE, stamp, explicit)
    assert item.due_date == _DAY and item.due_time == "23:59:59" and not item.needs_review
    conflict = resolve_deadline(
        item, DeadlineEvidence("announcement", _DAY, "Due 23:59:30", "23:59:30")
    )
    assert conflict.date_conflict and not conflict.due_time and len(conflict.deadline_evidence) == 4


def test_grade_rows_are_not_matched_by_order():
    other = replace(TASK, content_id="_12_1")
    rows = [("HW 1", GRADE)]
    items = merge_grade_deadlines(COURSE, [TASK, other], rows)
    assert len(items) == 3 and items[:2] == [TASK, other]
    assert items[-1].needs_review and items[-1].due_date == _DAY
    alone = merge_grade_deadlines(COURSE, [], rows)[0]
    assert alone.sources == ("grades",) and alone.needs_review
    [known] = merge_grade_deadlines(COURSE, [TASK], [("TST1001_Assignment 1", GRADE)])
    assert known.content_id == TASK.content_id and known.due_date == _DAY and not known.needs_review


def test_project_and_homework_with_same_number_and_exam_are_distinct():
    todo = DueItem(
        COURSE.bb_id, COURSE.code, COURSE.title, "Final Project - Part 1", _DAY, sources=("todo",)
    )
    hw = replace(TASK, content_id="", due_date=_DAY, sources=("announcement",))
    exam = replace(hw, kind="exam", title="Final Exam")
    other = replace(hw, title="Final Project - Part 2")
    assert len(merge_due_items([todo], [hw, exam, other])) == 4


def test_historical_announcement_matches_by_title_and_keeps_new_date():
    messages = [
        {"title": "Homework 1 released", "body_markdown": "Deadline: November 20, 2026."},
        {"title": "Assignment 1 update", "body_markdown": "Deadline: December 27, 2026."},
    ]
    notices = parse_announcement_due_items(messages, COURSE, today=date(2026, 12, 25))
    [item] = merge_due_items([], notices, [TASK])
    [item] = merge_grade_deadlines(COURSE, [item], [("Assignment1", GRADE)])
    assert item.content_id == TASK.content_id and item.title == TASK.title and item.date_conflict
    assert item.due_date == _DAY and len(item.deadline_evidence) == 3
    assert "2026-11-20" in item.review_reasons[0]
    assert MISSING_DATE not in item.review_reasons


def test_nine_reports_fill_unknown_dates_without_duplicate_tasks():
    for i in range(3):
        label = f"Assignment {i + 1}"
        task = replace(TASK, title=label)
        stamp = DeadlineEvidence("detail", _DAY, "December 27, 2026 11:59 PM", "23:59")
        [item] = merge_grade_deadlines(COURSE, [task], [(label, GRADE)])
        item = resolve_deadline(item, stamp)
        assert item.due_time == "23:59" and not item.needs_review
        for name, expected in [
            (f"Homework {i + 1}", label),
            (f"Final Project Part {('I', 'II', 'III')[i]}", f"Final Project - Part {i + 1}"),
        ]:
            notices = parse_announcement_due_items(
                [
                    {
                        "title": name + " Released",
                        "body_markdown": "Only one member should submit the ZIP file by 23:59 on Sunday, 27 December 2026.",
                    }
                ],
                COURSE,
            )
            [merged] = merge_due_items([], notices, [replace(task, title=expected)])
            [merged] = merge_grade_deadlines(COURSE, [merged], [(expected, GRADE)])
            merged = resolve_deadline(merged, stamp)
            assert (
                merged.due_date == _DAY and not merged.needs_review and merged.due_time == "23:59"
            )
            assert set(merged.sources) == {"announcement", "content", "grades", "detail"}


def test_same_course_checkboxes_never_spread_from_grade_only_record(tmp_path):
    from bb_sync.core.due import write_due_markdown

    items = merge_grade_deadlines(
        COURSE,
        [],
        [
            ("Assignment 1", GRADE),
            ("Assignment 1", replace(GRADE, day=date(2026, 11, 23))),
            ("Lab 1", GRADE),
        ],
    )
    path = tmp_path / "due.md"
    write_due_markdown(path, [COURSE], items, today=_DAY)
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **", 1), encoding="utf-8"
    )
    write_due_markdown(path, [COURSE], items, today=_DAY)
    assert path.read_text(encoding="utf-8").count("- [x] **") == 1


def test_todo_keeps_distinct_times_and_collapses_repeated_rows():
    times = ["08:00", "9:00 PM", "21:00", "8:00 am"]
    rows = [{"title": "Report", "due_text": f"Due 12/27/26 {t}"} for t in times]
    [item] = parse_due_entries(rows, COURSE)
    assert item.date_conflict and item.needs_review and not item.due_time
    assert [e.time for e in item.deadline_evidence] == ["08:00", "21:00"]
    assert item.due_date == _DAY and item.as_dict()["due_time"] is None
    text = build_due_markdown([COURSE], [item], today=_DAY)
    assert "08:00" in text and "21:00" in text and "待核对" in text
    [duplicate] = parse_due_entries(rows[1:3], COURSE)
    assert duplicate.due_time == "21:00" and not duplicate.needs_review
    assert len(duplicate.deadline_evidence) == 1


def test_todo_keeps_both_clocks_on_same_row_and_ignores_offsets():
    raw = "Due 12/27/26 下午 5:00 / 晚上 11:59 (UTC+08:00)"
    assert extract_times(raw) == ("17:00", "23:59")
    [item] = parse_due_entries([{"title": "Report", "due_text": raw}], COURSE)
    assert item.date_conflict and not item.due_time
    assert {e.time for e in item.deadline_evidence} == {"17:00", "23:59"}


@pytest.mark.parametrize(("kind", "title"), [("exam", "Final Exam"), ("quiz", "Quiz 1")])
@pytest.mark.parametrize("with_todo", [False, True])
def test_grade_date_cannot_replace_exam_day(kind, title, with_todo):
    held, due = date(2027, 4, 15), date(2027, 4, 20)
    [event] = parse_announcement_due_items(
        [{"title": title, "body": f"{title} will be held on April 15, 2027."}],
        COURSE,
        today=date(2027, 4, 1),
    )
    grade = DeadlineEvidence("grades", due, "Due Apr 20, 2027")
    todo = parse_due_entries([{"title": title, "due_text": "Due 04/15/27"}], COURSE)
    rows = merge_due_items(todo if with_todo else [], [event])
    items = merge_grade_deadlines(COURSE, rows, [(COURSE.code + "_" + title, grade)])
    assert len(items) == 2
    by_kind = {t.kind: t for t in items}
    assert by_kind[kind].due_date == held and by_kind[kind].sources == ("announcement",)
    assert grade in by_kind["task"].deadline_evidence
    assert by_kind["task"].date_conflict is with_todo
    if not with_todo:
        assert by_kind["task"].due_date == due and by_kind["task"].sources == ("grades",)
    assert resolve_deadline(event, grade).due_date == held
    for row in items:
        assert row.needs_review
        assert any(str(held) in note and str(due) in note for note in row.review_reasons)


def test_same_name_same_date_only_links_grades_to_actual_task():
    event = replace(
        TASK,
        kind="quiz",
        title="Quiz 1",
        content_id="",
        due_date=_DAY,
        sources=("announcement",),
        review_reasons=(),
    )
    task = replace(TASK, title=event.title)
    unchanged, result = merge_grade_deadlines(COURSE, [event, task], [(event.title, GRADE)])
    assert unchanged == event
    assert result.due_date == _DAY and result.sources == ("content", "grades")
    assert not result.needs_review


def test_inferred_year_is_visible_until_anchor_and_explicit_years_cannot_be_merged():
    old = _DAY.replace(year=2025)
    fragment = DeadlineEvidence(
        "content", _DAY, "Due December 27 at 12:00", "12:00", year_inferred=True
    )
    inferred = resolve_deadline(TASK, fragment)
    assert inferred.year_unverified
    assert "年份为推断" in build_due_markdown([COURSE], [inferred], today=_DAY)
    assert inferred.deadline_evidence[0].as_dict()["year_inferred"] is True
    dated = replace(GRADE, day=old, text="Due December 27, 2025")
    anchored = resolve_deadline(inferred, dated)
    assert anchored.due_date == old and not anchored.needs_review and not anchored.year_unverified
    assert anchored.due_time == "12:00" and anchored.deadline_evidence[0].text == fragment.text
    assert "年份为推断" not in build_due_markdown([COURSE], [anchored], today=_DAY)
    assert resolve_deadline(anchored) == anchored
    explicit = replace(fragment, year_inferred=False, text="Due December 27, 2026 at 12:00")
    conflict = resolve_deadline(TASK, explicit, dated)
    assert conflict.needs_review and conflict.date_conflict and not conflict.due_time
    assert {e.day for e in conflict.deadline_evidence} == {_DAY, old}
    assert resolve_deadline(inferred, replace(dated, day=old.replace(day=26))).date_conflict


@pytest.mark.parametrize(
    ("left", "right", "kind"),
    [
        ("Quiz 1", "Quiz 2", "quiz"),
        ("Quiz-1", "Quiz #2", "quiz"),
        ("Quiz 1 (Model A)", "Quiz 1 (Model B)", "quiz"),
        ("Quiz on Computing", "Quiz on Learning", "quiz"),
        ("第1次测验", "第2次测验", "quiz"),
        ("Exam 1", "Exam 2", "exam"),
        ("Final Exam", "Midterm Exam", "exam"),
    ],
)
def test_same_day_todo_and_distinct_announcement_events_stay_independent(left, right, kind):
    todo = parse_due_entries([{"title": left, "due_text": "Due 12/27/26"}], COURSE)
    notice = {"title": right, "body": "Date: December 27, 2026"}
    events = parse_announcement_due_items([notice, notice], COURSE, today=_DAY)
    merged = merge_due_items(todo, events)
    assert [(t.kind, t.title, t.sources) for t in merged] == [
        ("task", left, ("todo",)),
        (kind, right, ("announcement",)),
    ]
    assert all(t.due_date == _DAY and not t.aliases for t in merged)
    assert build_due_markdown([COURSE], merged, today=_DAY).count("\n- [ ] **") == 2


def test_duplicate_event_input_deduplicates_only_matching_identity():
    event = DueItem(
        COURSE.bb_id,
        COURSE.code,
        COURSE.title,
        "Quiz 1",
        _DAY,
        kind="quiz",
        sources=("announcement",),
    )
    distinct = [
        replace(event, title="Quiz 2"),
        replace(event, title="Quiz 1 extra"),
        replace(event, course_id="_2_1"),
        replace(event, kind="exam"),
        replace(event, due_date=_DAY.replace(day=28)),
    ]
    assert merge_due_items([], [event, *distinct, event]) == [event, *distinct]


@pytest.mark.parametrize(
    ("first", "second"), [("Quiz 1-2", "Quiz 12"), ("Quiz α", "Quiz β"), ("Exam C", "Exam C++")]
)
def test_event_matching_keeps_distinct_number_groups_and_subjects(first, second):
    kind = "exam" if first.startswith("Exam") else "quiz"
    event = DueItem(
        COURSE.bb_id, COURSE.code, COURSE.title, first, _DAY, kind=kind, sources=("announcement",)
    )
    other = replace(event, title=second)
    assert merge_due_items([event], [other]) == [event, other]
    assert merge_due_items([event], [replace(event, title=first.upper())]) == [event]


# 多来源冲突的命令行输出


@pytest.mark.parametrize("command", ["due", "run"])
def test_cross_source_deadlines_reach_both_outputs(cli, command, courses, previous, monkeypatch):
    """考试日不能变成评分日。多次交付不能静默只取一次，公告改期不能复用旧时刻。"""
    from bb_sync.blackboard.models import DeadlineEvidence

    lecture, writing = courses
    notices = [
        {
            "posted_to": lecture.title,
            "title": "Final Exam",
            "body": "Final Exam will be held on April 15, 2098.",
        },
        {
            "posted_to": lecture.title,
            "title": "Assignment 2",
            "body": "Due date moved from December 26, 2026 at 12:00 to December 27, 2026.",
        },
        {
            "posted_to": lecture.title,
            "title": "Assignment 3",
            "body": "Submission opens December 26, 2026 and closes December 28, 2026 at 23:59.",
        },
    ]
    monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda p: notices)
    grades = [("Final Exam", DeadlineEvidence("grades", date(2098, 4, 20), "Due 4/20/2098"))]
    monkeypatch.setattr(
        service.deadlines, "read_grade_deadlines", lambda p, c: grades if c == lecture else []
    )
    report = ContentEntry(
        writing.bb_id,
        "_300_1",
        "Project",
        "Submit the report by December 27, 2026 at 12:00. Submit slides by December 27, 2026 at 17:00.",
        "",
    )
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(entries=[report] if c == writing else [], pages=1),
    )
    args = ["--json", command, "--root", str(previous.parent)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert data["due_complete"] and data["review_count"] == 3 and data["date_conflicts"] == 1
    items = data["items" if command == "due" else "due_items"]
    assert len(items) == 5
    events = [x for x in items if x["title"] == "Final Exam"]
    assert all(x["needs_review"] for x in events)
    assert {(x["kind"], x["due_date"]) for x in events} == {
        ("exam", "2098-04-15"),
        ("task", "2098-04-20"),
    }
    dates = {x["title"]: (x["due_date"], x["due_time"]) for x in items}
    assert dates["Assignment 2"] == ("2026-12-27", None)
    assert dates["Assignment 3"] == ("2026-12-28", "23:59")
    assert dates["Project"] == ("2026-12-27", None)
    md = previous.read_text(encoding="utf-8")
    assert all(
        s in md
        for s in ("12:00", "17:00", "截止时间冲突", "2098-04-15", "2098-04-20", "保留纸质版")
    )
    assert md.count("\n- [ ] **") == 5
    assert cli(args).json()["due_file_status"] == "unchanged"
