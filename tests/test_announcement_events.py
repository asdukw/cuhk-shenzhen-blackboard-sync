"""核对公告归属、测验与考试场次、改期、取消以及只依赖公告的命令行输出。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import (
    ContentEntry,
    ContentScan,
    Course,
    DeadlineEvidence,
    DueFileStatus,
    DueItem,
)
from bb_sync.blackboard.scraper import group_announcement_entries, parse_announcement_due_items
from bb_sync.core import due, service
from conftest import file_snapshot, native_assignment

# 公告与课程归属


def test_ambiguous_code_keeps_other_announcements_and_only_flags_candidates():
    courses = [
        Course("_1_1", "TST1001:Writing (Term 1)"),
        Course("_2_1", "TST1001:Writing (Term 2)"),
        Course("_3_1", "MTH2002:Analysis"),
    ]
    known = {"posted_to": "tst1001:Writing   (Term 2)", "title": "Assignment 1"}
    entries = [
        {"posted_to": "TST1001:Writing", "title": "Assignment 2"},
        known,
        {"posted_to": "Institution", "title": "TST1001"},
        {"posted_to": "ABC3003:TST1001", "title": "Assignment 3"},
    ]
    ambiguous: dict[str, list[str]] = {}
    groups = group_announcement_entries(entries, courses, ambiguous=ambiguous)
    assert groups == {"_1_1": [], "_2_1": [known], "_3_1": []}
    assert ambiguous == {"_1_1": ["Assignment 2"], "_2_1": ["Assignment 2"]}
    assert group_announcement_entries(entries, courses) == groups


def test_cross_listed_announcement_only_flags_multiple_selected_matches():
    courses = [Course("_1_1", "TST1001:Test"), Course("_2_1", "MTH2002:Math")]
    entry = {
        "posted_by": "Posted by: X\nPosted to: tst1001/MTH2002:Combined",
        "title": "Final Project",
    }
    ambiguous: dict[str, list[str]] = {}
    groups = group_announcement_entries([entry], courses[:1], ambiguous=ambiguous)
    assert groups == {"_1_1": [entry]} and not ambiguous
    groups = group_announcement_entries([entry], courses, ambiguous=ambiguous)
    assert groups == {"_1_1": [], "_2_1": []}
    assert ambiguous == {"_1_1": ["Final Project"], "_2_1": ["Final Project"]}


def test_duplicate_full_titles_keep_private_data_out_of_ambiguity_hints():
    target = "TST1001:Writing"
    courses = [Course("_1_1", target), Course("_2_1", target)]
    entries = [
        {
            "posted_to": target,
            "title": "**Essay**\n[Due](https://example.invalid/?secret) /webapps/test?secret",
            "body_markdown": "私密正文",
        },
        {"posted_to": target, "title": "//example.invalid/?secret", "body_markdown": "私密正文"},
        {"posted_to": target, "title": "", "body_markdown": "私密正文"},
        {"posted_to": target, "title": "x" * 200},
    ]
    ambiguous: dict[str, list[str]] = {}
    groups = group_announcement_entries(entries, courses, ambiguous=ambiguous)
    assert groups == {"_1_1": [], "_2_1": []}
    assert ambiguous == {c.bb_id: ["Essay Due", "(无标题)", "(无标题)", "x" * 120] for c in courses}


@pytest.mark.parametrize("by_code", [True, False])
def test_included_retired_course_keeps_its_own_announcements(
    cli, courses, tmp_path, config_file, monkeypatch, by_code
):
    """按代码退役后仍可临时读取简称，按标题退役后仍可精确认回目录中的课程。"""
    course = Course("_1_1", "CSC5010: Writing (Term 1)")
    courses[:] = [course]
    target = course.code if by_code else course.title
    config_file.write_text(f"include: all\nretired: ['{target}']\n", encoding="utf-8")
    notice = {"posted_to": target, "title": "Assignment 1 due January 14, 2098"}
    monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda page: [notice])
    result = cli(["--json", "due", "--include-retired", "--root", str(tmp_path)]).json()
    assert result["due_complete"]
    [item] = result["items"]
    assert (item["course_id"], item["title"]) == (course.bb_id, "Assignment 1")


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("seeded", [False, True], ids=["new-root", "existing-files"])
def test_retired_id_cannot_reassign_other_term_notice(
    cli, command, seeded, courses, config_file, tmp_path, monkeypatch
):
    """同课号的旧课退出目录后，即使仅按 ID 退役也不能转投给新学期。"""
    old = Course("_100_1", "CSC5010: ML (2025-26 Term 1)")
    new = Course("_200_1", "CSC5010: ML (2026-27 Term 1)")
    courses[:] = [old, new]
    foreign = {"posted_to": old.title, "title": "Assignment 1 due January 14, 2098"}
    welcome = {"posted_to": new.title, "title": "Welcome"}
    monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda p: [foreign, welcome])
    args = ["--json", command, "--root", str(tmp_path)]
    files = [tmp_path / "due.md"]
    if seeded:
        seed = cli(args).json()
        assert seed["due_complete"]
        [item] = seed["items" if command == "due" else "due_items"]
        assert item["course_id"] == old.bb_id
        if command == "run":
            files.extend(tmp_path / c.slug / "announcements.md" for c in courses)
        args.extend(["--course", new.code])
    before = [file_snapshot(p) for p in files if p.exists()]
    courses[:] = [new]
    config_file.write_text("include: all\nretired: ['_100_1']\n", encoding="utf-8")
    data = cli(args).json()
    assert data["items" if command == "due" else "due_items"] == []
    [row] = data["due_coverage"]
    assert not row["announcement_ok"] and row["ambiguous_announcements"] == [foreign["title"]]
    assert not data["due_complete"]
    assert [file_snapshot(p) for p in files if p.exists()] == before
    if not seeded:
        assert not (tmp_path / new.slug / "announcements.md").exists()


def test_cross_listed_notice_accepts_matching_term():
    course = Course("_200_1", "CSC5010: ML (2026-27 Term 1)")
    notice = {"posted_to": "MDS5122/CSC5010: ML (2026–27 Semester 1)", "title": "Welcome"}
    assert group_announcement_entries([notice], [course]) == {course.bb_id: [notice]}


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("hidden", [True, False], ids=["retired-title", "outside-scope"])
def test_scoped_recheck_cannot_recover_task_from_wrong_course(
    cli, command, courses, config_file, tmp_path, monkeypatch, hidden
):
    """复查时别课的同名同日作业不能用来证明旧清单完整。"""
    owner = Course("_1_1", "CSC5010/MDS5122: Linear Algebra")
    selected = Course("_2_1", "MDS5122: Robotics")
    courses[:] = [selected] if hidden else [owner, selected]
    if hidden:
        config_file.write_text(f"include: all\nretired: ['{owner.title}']\n", encoding="utf-8")
    notice = {
        "title": "Assignment 1",
        "posted_to": selected.title,
        "body_markdown": "Assignment 1 due January 14, 2098.",
        "posted_on": "December 11, 2097",
    }
    foreign = dict(notice, posted_to="", posted_by="Posted to: csc5010/mds5122: LINEAR   algebra")
    reader = Mock(side_effect=[[notice], [], [foreign]])
    monkeypatch.setattr(scraper, "scrape_announcement_entries", reader)
    args = ["--json", command, "--course", selected.code, "--root", str(tmp_path)]
    assert cli(args).json()["due_complete"]
    files = [tmp_path / "due.md"]
    if command == "run":
        files.append(tmp_path / selected.slug / "announcements.md")
    before = [file_snapshot(p) for p in files]
    result = cli(args).json()
    assert reader.call_count == 3
    assert not result["due_complete"] and result["due_file_status"] == "skipped_incomplete"
    assert result["items" if command == "due" else "due_items"] == []
    [coverage] = result["due_coverage"]
    assert coverage["announcement_rechecks"] == 1 and not coverage["announcement_ok"]
    assert [file_snapshot(p) for p in files] == before


@pytest.mark.parametrize("command", ["due", "run"])
def test_scoped_code_fallback_uses_all_known_candidates(
    cli, command, courses, tmp_path, monkeypatch
):
    """筛选不能消除真实歧义；只有一个候选的交叉代码仍可正常匹配。"""
    a, b = courses
    known = {
        "posted_to": f"DDA5001/{a.code}: Linear Algebra",
        "title": "Assignment 1 due January 14, 2098",
    }
    ambiguous = {
        "posted_to": f"{b.code}/{a.code}: Combined",
        "title": "Assignment 2 due January 15, 2098",
    }
    reader = Mock(side_effect=[[known], [known, ambiguous]])
    monkeypatch.setattr(scraper, "scrape_announcement_entries", reader)
    fetch = Mock(wraps=scraper.scrape_courses)
    monkeypatch.setattr(scraper, "scrape_courses", fetch)
    args = ["--json", command, "--course", a.code, "--root", str(tmp_path)]
    first = cli(args).json()
    assert first["due_complete"] and first["courses"] == [a.code]
    before = file_snapshot(tmp_path / "due.md")
    second = cli(args).json()
    assert fetch.call_count == reader.call_count == 2
    assert not second["due_complete"] and second["due_file_status"] == "skipped_incomplete"
    [coverage] = second["due_coverage"]
    assert coverage["ambiguous_announcements"] == [ambiguous["title"]]
    assert not coverage["announcement_ok"] and coverage["course_id"] == a.bb_id
    assert file_snapshot(tmp_path / "due.md") == before
    for data in (first, second):
        [item] = data["items" if command == "due" else "due_items"]
        assert item["title"] == "Assignment 1"
    assert not (tmp_path / b.code).exists()


# 测验、考试与其他日期

_COURSE = Course("_11_1", "TST1001")
_TODAY = date(2026, 12, 25)


def _events(title: str, body: str, posted: str = "November 25, 2026"):
    notice = {"title": title, "body_markdown": body, "posted_on": posted}
    items = parse_announcement_due_items([notice, dict(notice)], _COURSE, today=_TODAY)
    return [
        (i.kind, i.title, i.due_date.isoformat() if i.due_date else None)
        for i in items
        if i.kind in ("quiz", "exam")
    ]


@pytest.mark.parametrize("first", [1, 17, 18, 26, 27, 28])
def test_filter_each_date_after_matching_event_numbers(first):
    events = _events(
        "Quiz Schedule",
        f"Quiz 1 on December {first}, 2026. Quiz 2 on December 28, 2026.",
    )
    expected = [("quiz", "Quiz Schedule · Quiz 2", "2026-12-28")]
    if first >= 18:
        expected.insert(0, ("quiz", "Quiz Schedule · Quiz 1", f"2026-12-{first}"))
    assert events == expected


@pytest.mark.parametrize(
    ("kind", "first", "second", "link"),
    [
        ("quiz", "Quiz 1", "Quiz 2", " and "),
        ("quiz", "Quiz #1", "Quiz #2", " & "),
        ("quiz", "第1次测验", "第2次测验", "及"),
        ("exam", "Exam 1", "Exam 2", ", "),
        ("exam", "第一次考试", "第二次考试", "和"),
    ],
)
@pytest.mark.parametrize("same_day", [True, False])
def test_numbered_title_does_not_hide_second_event(kind, first, second, link, same_day):
    title = first + link + second
    body = (
        "Date: 2026年12月27日"
        if same_day
        else f"{first} on December 27, 2026.\n{second} on December 28, 2026."
    )
    assert _events(title, body) == [
        (kind, first, "2026-12-27"),
        (kind, second, "2026-12-27" if same_day else "2026-12-28"),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "Quiz 1 and Quiz 2 will be held on December 27, 2026.",
        "Both quizzes will be held on December 27, 2026.",
        "Quiz 1 on December 27, 2026. Quiz 2 on December 27, 2026.",
    ],
)
def test_one_date_in_body_with_both_numbers_in_title(body):
    assert _events("Quiz 1 and Quiz 2", body) == [
        ("quiz", "Quiz 1", "2026-12-27"),
        ("quiz", "Quiz 2", "2026-12-27"),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "Quiz 1 **Date**: Dec. 27, 2026\nQuiz 2 **Date**: Dec. 28, 2026",
        "Quiz 1: December 27, 2026; Quiz 2: December 28, 2026",
        "Quiz 1: December 27, 2026 and Quiz 2: December 28, 2026",
        "Quiz 1\n\nDate: Sunday, December 27, 2026\nQuiz 2\n\nDate: Monday, December 28, 2026",
        "Quiz 1 on December 27, 2026. Quiz 1 on December 27, 2026. Quiz 2 on December 28, 2026.",
        "Quiz 1 on December 27, 2026. Report due December 29. Quiz 2 on December 28, 2026.",
    ],
)
def test_only_dates_attached_to_each_event_are_retained(body):
    assert _events("Quiz", body) == [
        ("quiz", "Quiz 1", "2026-12-27"),
        ("quiz", "Quiz 2", "2026-12-28"),
    ]


def test_posting_date_is_per_event_and_does_not_reassign_a_number():
    assert _events(
        "Quiz",
        "Quiz 1 on December 23. Quiz 2 on December 28. Quiz 3 on January 5.",
        "December 24, 2026",
    ) == [
        ("quiz", "Quiz 2", "2026-12-28"),
        ("quiz", "Quiz 3", "2027-01-05"),
    ]


def test_title_with_two_dates():
    assert _events("Quiz 1 on December 27, 2026; Quiz 2 on December 28, 2026", "") == [
        ("quiz", "Quiz 1", "2026-12-27"),
        ("quiz", "Quiz 2", "2026-12-28"),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "Review Quiz 1 before Quiz 2 on December 28, 2026.",
        "Review Quiz 1 on December 27, 2026. Quiz 2 on December 28, 2026.",
        "Quiz 1 review session on December 27. Quiz 2 on December 28.",
        "Quiz 1: date to be announced. Quiz 2 on December 28.",
        "Quiz 1 was cancelled. Project 1 due December 27. Quiz 2 on December 28.",
    ],
)
def test_review_or_missing_date_cannot_become_a_future_quiz(body):
    assert _events("Quiz", body) == [("quiz", "Quiz 2", "2026-12-28")]


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("期末考试", "期末考试将于2030年4月15日举行，请提前复习。"),
        ("期末考试", "期末考试将于2030年4月15日举行。请提前复习。"),
        ("期末考试", "期末考试将于4月15日举行，请在4月12日前复习完毕。"),
        ("期末考试", "期末考试将于4月15日举行，占总成绩的40%。"),
        ("期末考试", "期末考试将于2030年4月15日下午2点举行，请提前复习。"),
        ("期末考试", "期末考试将于4月15日（周一）14:00在教学楼B201举行，占总成绩40%。"),
        ("期末考试", "期末考试定于4月15日上午9点30分在考场A101进行，请在4月12日前复习。"),
        (
            "Final Exam",
            "Our final exam will take place on April 15, 2030 and will count for 40% of your final grade.",
        ),
        ("Final Exam", "The exam will be held on April 15 and accounts for 40% of your grade."),
        (
            "Final Exam",
            "The exam will be held on April 15 at 14:00 and accounts for 40% of your grade.",
        ),
        (
            "Final Exam",
            "The exam is scheduled for Monday, April 15, 2030 at 2 PM in Room B205 and counts for 40% of your grade.",
        ),
        (
            "Final Exam",
            "The exam will take place on April 15 (Monday) in LT-2 at 2:30 pm, accounting for 40% of your grade.",
        ),
    ],
)
def test_exam_schedule_survives_review_and_grade_notes(title, body):
    assert _events(title, body, "April 1, 2030") == [("exam", title, "2030-04-15")]


@pytest.mark.parametrize(
    "body",
    [
        "Please disregard the previous announcement that the exam will be held on "
        "December 27, 2026 and accounts for 40% of your grade. The exam will be held on December 28.",
        "Ignore the earlier notice saying the exam will be held on December 27. "
        "The exam will be held on December 28.",
        "Please disregard the previous notice, which said the exam will be held on December 27. "
        "The exam will be held on December 28.",
        "请忽略上次通知中的“期末考试将于12月27日下午2点举行”。期末考试将于12月28日举行。",
        "请忽略之前的考试安排，期末考试将于12月28日举行。",
        "Please disregard the previous announcement. The exam will be held on December 28.",
        "Please do not disregard the announcement that the exam will be held on December 28.",
    ],
)
def test_discard_only_the_withdrawn_exam_date(body):
    assert _events("Exam", body) == [("exam", "Exam", "2026-12-28")]


def test_two_confirmed_exam_dates_with_grade_notes():
    body = (
        "The exam will be held on December 27 at 14:00 and accounts for 40% of your grade. "
        "The exam will be held on December 28 in Room 301 and counts for 60% of your grade."
    )
    assert _events("Exam", body) == [("exam", "Exam", "2026-12-27"), ("exam", "Exam", "2026-12-28")]


def test_grade_note_keeps_the_numbered_quiz_on_its_own_day():
    body = "Quiz 1 is scheduled for April 15 and counts for 10% of the grade. Quiz 2 on April 16."
    assert _events("Quiz", body, "April 1, 2030") == [
        ("quiz", "Quiz 1", "2030-04-15"),
        ("quiz", "Quiz 2", "2030-04-16"),
    ]


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("期末考试", "期末考试复习课将于4月15日举行，请提前复习。"),
        ("期末考试", "期末考试成绩将于4月15日公布，占总成绩的40%。"),
        ("期末考试", "期末考试资料将于4月15日开放，请提前复习。"),
        ("期末考试", "期末考试说明会将于4月15日举行，请提前复习。"),
        ("期末考试", "若期末考试将于4月15日举行，请提前复习。"),
        ("期末考试", "若期末考试将于4月15日下午2点举行，请提前复习。"),
        ("期末考试", "期末考试说明会将于4月15日（周一）下午2点在A201举行，请提前复习。"),
        (
            "Final Exam",
            "The exam review will be held on April 15 at 14:00 and counts for 10% of the grade.",
        ),
        (
            "Final Exam",
            "The exam will be held on April 15 for practice and counts for 0% of the grade.",
        ),
        (
            "Final Exam",
            "Final exam grades will be released on April 15 and count for 40% of your grade.",
        ),
        ("Final Exam", "Exam review will take place on April 15 and count for 5% of your grade."),
        (
            "Final Exam",
            "If the exam takes place on April 15 and counts for 40% of our grade, will we have a break?",
        ),
    ],
)
def test_review_and_grade_notes_cannot_turn_other_dates_into_exams(title, body):
    assert not _events(title, body, "April 1, 2030")


def test_exam_covering_quiz_and_separately_scheduled_quiz():
    events = _events(
        "Exam and Quiz Schedule",
        "The final exam covers Quiz 1-3 and is set for December 27. Quiz 4 on December 28.",
    )
    assert [(kind, day) for kind, _, day in events] == [
        ("exam", "2026-12-27"),
        ("quiz", "2026-12-28"),
    ]
    assert "Quiz 4" in events[1][1]


def test_different_day_exam_and_quiz_in_both_orders():
    events = _events("Schedule", "Quiz 1 on December 27. Exam 2 on December 28.")
    assert events == [
        ("quiz", "Schedule · Quiz 1", "2026-12-27"),
        ("exam", "Schedule · Exam 2", "2026-12-28"),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "Quiz 1 has been moved from December 26 to December 28.",
        "Quiz 1 has been rescheduled from Dec. 26 to Dec. 28.",
        "Quiz 1: December 28, 2026",
        "Quiz 1 December 28, 2026",
        "Quiz 1\nDecember 28, 2026",
    ],
)
def test_rescheduling_and_adjacent_number_cannot_hide_the_date(body):
    assert _events("Quiz", body) == [("quiz", "Quiz 1", "2026-12-28")]


@pytest.mark.parametrize(
    "body",
    [
        "Upload your code by December 27.",
        "Quiz 1 registration closes on December 27.",
        "请于12月27日上交报告。",
        "测验报名于12月27日开始。",
        "12月27日前上传论文。",
        "Review Quiz 1 and Quiz 2 on December 27.",
        "Answers to Quiz 1 posted on December 27.",
        "Quiz 1 solutions released on Dec. 27.",
    ],
)
def test_unrelated_dates_do_not_become_events(body):
    assert not _events("Quiz Schedule", body)


@pytest.mark.parametrize(
    "title", ["Dec. 27, 2026 - Quiz 1", "Quiz 1 (Dec. 27, 2026)", "12月27日随堂测验"]
)
def test_date_before_or_after_title_keyword(title):
    assert _events(title, "") == [("quiz", title, "2026-12-27")]


def test_event_aliases_do_not_erase_sections():
    entries = [
        {"title": label, "body": "Date: December 27, 2026"}
        for label in ["Quiz 1", "Quiz #1", "Quiz-1", "Quiz 1 (A)", "Quiz 1 (B)", "Quiz 2"]
    ]
    items = parse_announcement_due_items(entries, _COURSE, today=_TODAY)
    assert [t.title for t in items] == ["Quiz 1", "Quiz 1 (A)", "Quiz 1 (B)", "Quiz 2"]


def test_background_before_posting_does_not_hide_exam_schedule():
    assert _events(
        "Final Exam", "As announced December 1, the date is December 27, 2026.", "December 12, 2026"
    ) == [("exam", "Final Exam", "2026-12-27")]


def test_old_exam_mention_does_not_consume_quiz_in_next_sentence():
    assert _events("Schedule", "The final exam covers Quiz 1. Quiz 2 on Dec 28, 2026.") == [
        ("quiz", "Schedule · Quiz 2", "2026-12-28")
    ]


def test_quiz_heading_cannot_rename_a_different_exam():
    events = _events("Quiz 1", "Quiz 1 on December 27. Final Exam on December 28.")
    assert events == [("quiz", "Quiz 1", "2026-12-27"), ("exam", "Final Exam", "2026-12-28")]


def test_explicit_change_after_a_previous_event():
    events = _events("Quiz", "Quiz 1 on December 27. Quiz 2 was moved from Dec. 26 to Dec. 28.")
    assert events == [("quiz", "Quiz 1", "2026-12-27"), ("quiz", "Quiz 2", "2026-12-28")]


def test_day_before_notice_is_not_attached_to_later_assignment():
    assert not _events(
        "Quiz 1", "Quiz 1 was on December 4. Submit your code by December 28.", "December 12, 2026"
    )


@pytest.mark.parametrize(
    ("title", "body", "names"),
    [
        (
            "Quiz 1 and Quiz 2",
            "The first will be held on December 27. The second on December 28.",
            ["Quiz 1", "Quiz 2"],
        ),
        (
            "Quiz 1 and Quiz 2",
            "The first quiz is on December 27 and the second quiz is on December 28.",
            ["Quiz 1", "Quiz 2"],
        ),
        (
            "Quiz Schedule",
            "Quiz 3 and Quiz 4 will take place on December 27 and December 28, respectively.",
            ["Quiz Schedule · Quiz 3", "Quiz Schedule · Quiz 4"],
        ),
        (
            "测验安排",
            "第一次测验和第二次测验分别于12月27日和12月28日举行。",
            ["测验安排 · 第一次测验", "测验安排 · 第二次测验"],
        ),
        (
            "Quiz 3 and Quiz 4",
            "They are on December 27 and December 28 respectively.",
            ["Quiz 3", "Quiz 4"],
        ),
    ],
)
def test_two_dates_have_explicit_pairing(title, body, names):
    assert _events(title, body) == [
        ("quiz", names[0], "2026-12-27"),
        ("quiz", names[1], "2026-12-28"),
    ]


def test_ordered_events_filter_only_the_old_one():
    assert _events("Quiz 1 and Quiz 2", "The first on December 1. The second on December 28.") == [
        ("quiz", "Quiz 2", "2026-12-28")
    ]


def test_date_heading_for_review_is_not_a_quiz():
    assert _events("Quiz 1", "December 27: Quiz 1 review. Quiz 1 on December 29.") == [
        ("quiz", "Quiz 1", "2026-12-29")
    ]


# 场次、日期与同文作业


def _parse_sessions(title: str, body: str):
    entry = {"title": title, "body_markdown": body, "posted_on": "November 25, 2026"}
    items = parse_announcement_due_items([entry], _COURSE, today=_TODAY)
    events = [i for i in items if i.kind in ("quiz", "exam") and i.due_date]
    tasks = [i for i in items if i.kind == "assignment"]
    return events, tasks


def _check_sessions(events, *sessions, kind="quiz"):
    """逐场匹配编号与日期，防止数量相同但两个编号被调换。"""
    assert len(events) == len(sessions)
    for name, day in sessions:
        [event] = [i for i in events if name.casefold() in i.title.casefold()]
        assert event.kind == kind and event.due_date == date(2026, 12, day)


@pytest.mark.parametrize("position", ["before", "after"])
@pytest.mark.parametrize(
    "other",
    [
        "Registration deadline: December 26.",
        "Please submit Assignment 1 by December 29.",
        "The scores for Quiz 1 will be released on December 30.",
    ],
)
def test_ordered_pair_is_local_to_its_sentence(position, other):
    pair = "Quiz 1 and Quiz 2 will be held on December 27 and December 28, respectively."
    body = f"{other} {pair}" if position == "before" else f"{pair} {other}"
    events, tasks = _parse_sessions("Quiz 1 and Quiz 2", body)
    _check_sessions(events, ("Quiz 1", 27), ("Quiz 2", 28))
    if "Assignment 1" in other:
        [task] = tasks
        assert task.title == "Assignment 1" and task.due_date == date(2026, 12, 29)
    else:
        assert not tasks


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Quiz Schedule", "Quiz 1 on December 27 and Quiz 2 on December 28."),
        ("Quiz 1 and Quiz 2", "Quiz 1 on December 27. Quiz 2 on December 28."),
        ("Quiz 1 and Quiz 2", "December 27, 2026: Quiz 1. December 28, 2026: Quiz 2."),
        ("Quiz Schedule", "Dec. 27: Quiz 1\nDec. 28: Quiz 2"),
        ("Quiz Schedule", "December 28: Quiz 2. December 27: Quiz 1."),
        ("Quiz Schedule", "December 27: Quiz 1. Quiz 2 will take place on December 28."),
        ("Quiz Schedule", "Quiz 1 on December 27. December 28: Quiz 2."),
        (
            "Quiz 1 and Quiz 2",
            "Quiz 1 on Dec. 27. Quiz 2 on Dec. 28. Please review Quiz 1 by Dec. 26.",
        ),
        (
            "Quiz 1 and Quiz 2",
            "Quiz 1 and Quiz 2 on December 27 and December 28, respectively. Registration deadline: December 26.",
        ),
    ],
)
def test_each_date_stays_with_its_number(title, body):
    events, _ = _parse_sessions(title, body)
    _check_sessions(events, ("Quiz 1", 27), ("Quiz 2", 28))


@pytest.mark.parametrize(
    "body",
    [
        "第一次测验于12月27日举行，第二次测验于12月28日举行。",
        "第一次测验和第二次测验分别于12月27日和12月28日举行。报名截止日期为12月26日。",
        "12月27日：第一次测验。12月28日：第二次测验。",
        "12月28日：第二次测验。12月27日：第一次测验。",
    ],
)
def test_chinese_quiz_sessions(body):
    events, _ = _parse_sessions("测验安排", body)
    _check_sessions(events, ("第一次测验", 27), ("第二次测验", 28))


def test_three_sessions_with_a_real_assignment():
    events, tasks = _parse_sessions(
        "Assignment 1",
        "Assignment 1 due December 26. Quiz 1 on Dec 27. Quiz 2 on Dec 28. Quiz 3 on Dec 29.",
    )
    _check_sessions(events, ("Quiz 1", 27), ("Quiz 2", 28), ("Quiz 3", 29))
    [task] = tasks
    assert task.title == "Assignment 1" and task.due_date == date(2026, 12, 26)


@pytest.mark.parametrize(
    "extra",
    [
        "Review of Quiz 1 on December 28.",
        "Quiz 1 solutions will be posted on December 28.",
        "The scores for Quiz 1 will be released on December 28.",
        "Quiz 1 marks will be published on Dec. 28.",
        "The registration deadline for Quiz 2 is December 26, 2026.",
        "Please submit your absence request for Quiz 2 by December 26.",
        "The makeup quiz is cancelled on December 28.",
        "December 28: Quiz 1 review.",
    ],
)
def test_an_unrelated_date_does_not_add_an_event(extra):
    events, _ = _parse_sessions("Quiz Schedule", "Quiz 1 on December 27. " + extra)
    _check_sessions(events, ("Quiz 1", 27))


@pytest.mark.parametrize(
    "extra",
    [
        "第一次测验成绩将于12月28日公布。",
        "第二次测验报名截止日期为12月26日。",
        "请于12月26日前提交第二次测验请假申请。",
        "12月28日讲解第一次测验的参考答案。",
    ],
)
def test_chinese_non_event_date(extra):
    events, _ = _parse_sessions("测验安排", "第一次测验于12月27日举行。" + extra)
    _check_sessions(events, ("第一次测验", 27))


@pytest.mark.parametrize(
    "body",
    [
        "Please submit your absence request for Quiz 1 by December 26. The quiz is on December 27.",
        "The registration deadline is December 26. The test will be held on December 27.",
        "Please upload your work by December 26. Date: December 27.",
    ],
)
def test_earlier_deadline_does_not_consume_title(body):
    events, _ = _parse_sessions("Quiz 1", body)
    _check_sessions(events, ("Quiz 1", 27))


@pytest.mark.parametrize(
    ("title", "body", "day", "clock"),
    [
        (
            "Assignment 1",
            "Assignment 1 is due Dec. 28, 2026. Please review Quiz 2 on December 26.",
            28,
            "",
        ),
        (
            "Assignment 1",
            "Assignment 1 due December 26. Quiz 1 results will be announced December 28.",
            26,
            "",
        ),
        ("Quiz 1", "Please submit your answers to Quiz 1 by December 27 at 19:00.", 27, "19:00"),
    ],
)
def test_quiz_mention_does_not_replace_assignment(title, body, day, clock):
    events, tasks = _parse_sessions(title, body)
    assert not events
    [task] = tasks
    assert task.due_date == date(2026, 12, day) and task.due_time == clock


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Quiz 1", "Quiz 1 on December 27 has been moved to December 28."),
        ("Quiz Schedule", "Quiz 1 on December 27, 2026 has been moved to December 28, 2026."),
        (
            "Quiz 1",
            "Quiz 1 was originally scheduled for December 27. It will now be held on December 28.",
        ),
        ("Quiz 1: December 27, 2026", "The quiz has been rescheduled to December 28, 2026."),
        ("Quiz Schedule", "Quiz 1 has been postponed from December 27 to December 28."),
    ],
)
def test_rescheduled_quiz_replaces_old_day(title, body):
    events, _ = _parse_sessions(title, body)
    _check_sessions(events, ("Quiz 1", 28))


@pytest.mark.parametrize(
    "body",
    [
        "期末考试原定于12月27日，现改至12月28日。",
        "期末考试由12月27日改期至12月28日。",
    ],
)
def test_chinese_rescheduled_exam(body):
    events, _ = _parse_sessions("期末考试时间安排", body)
    [exam] = events
    assert exam.kind == "exam" and exam.due_date == date(2026, 12, 28)


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Quiz 1", "Quiz 1 on December 27 has been cancelled."),
        ("Quiz Schedule", "Quiz 1 on December 27 has been canceled."),
        ("Quiz 1 on December 27", "The quiz has been cancelled."),
        ("考试安排", "原定于12月27日举行的期末考试已取消。"),
        ("测验安排", "第一次测验于12月27日举行的安排已取消。"),
    ],
)
def test_cancelled_event_is_not_listed_on_the_old_day(title, body):
    events, _ = _parse_sessions(title, body)
    assert not events


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Quiz 1 on December 27 has been cancelled. Quiz 2 is on December 29.", [("Quiz 2", 29)]),
        ("Quiz 2 is on December 29. Quiz 1 on December 27 has been cancelled.", [("Quiz 2", 29)]),
        (
            "Quiz 1 on December 27 has been moved to December 28. Quiz 2 is on December 29.",
            [("Quiz 1", 28), ("Quiz 2", 29)],
        ),
        (
            "Quiz 2 is on December 29. Quiz 1 on December 27 has been moved to December 28.",
            [("Quiz 1", 28), ("Quiz 2", 29)],
        ),
    ],
)
def test_changes_only_affect_named_session(body, expected):
    events, _ = _parse_sessions("Quiz Schedule", body)
    _check_sessions(events, *expected)


def test_scheduled_makeup_exam_remains_a_separate_event():
    events, _ = _parse_sessions(
        "Exam schedule",
        "The final exam is scheduled for December 27. The make-up exam will be held on December 28.",
    )
    assert [i.kind for i in events] == ["exam", "exam"]
    assert {i.due_date for i in events} == {date(2026, 12, 27), date(2026, 12, 28)}


# 跨公告变更与场次选择


def _entries(*rows, kind="quiz"):
    changes = []
    items = parse_announcement_due_items(
        [{"title": t, "body": b, "posted_on": f"December {d}, 2026"} for t, b, d in rows],
        Course("_11_1", "TST1001"),
        today=date(2026, 12, 25),
        changes=changes,
    )
    return [(t.title, t.due_date.day) for t in items if t.kind == kind and t.due_date], changes


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("revision", ["cancel", "move", "undated"])
def test_notice_publication_order_and_exact_number(reverse, revision):
    text = {
        "cancel": "Quiz 1 on December 27 has been cancelled.",
        "move": "Quiz 1 moved from December 27 to December 28.",
        "undated": "Quiz 1 has been cancelled.",
    }[revision]
    rows = [
        ("Quiz 1", "Quiz 1 on December 27.", 10),
        ("Quiz 2", "Quiz 2 on December 27.", 10),
        ("Quiz 1 Update", text, 15),
    ]
    items, changes = _entries(*(reversed(rows) if reverse else rows))
    assert sorted(items) == (
        [("Quiz 1", 28), ("Quiz 2", 27)] if revision == "move" else [("Quiz 2", 27)]
    )
    [change] = changes
    assert change.old_date == (None if revision == "undated" else date(2026, 12, 27))
    assert change.cancelled == (revision != "move")


@pytest.mark.parametrize("day", [10, 15])
def test_cancellation_cannot_suppress_a_later_or_same_day_notice(day):
    items, _ = _entries(
        ("Quiz 1", "Quiz 1 on December 27 is cancelled.", 10),
        ("Quiz 1", "Quiz 1 on December 27.", day),
    )
    assert items == [("Quiz 1", 27)]


def test_changes_are_specific_to_section():
    items, _ = _entries(
        ("Quiz 1 Section A", "Quiz 1 on December 27.", 10),
        ("Quiz 1 Section B", "Quiz 1 on December 27.", 10),
        ("Quiz 1 Section A", "Quiz 1 on December 27 is cancelled.", 15),
    )
    assert items == [("Quiz 1 Section B", 27)]


@pytest.mark.parametrize(
    "extra",
    [
        "The lecture on December 27 has been cancelled.",
        "The meeting has been moved to December 28.",
        "The quiz room has been changed to Room 101.",
        "The quiz has not been cancelled.",
        "The quiz hasn't been cancelled.",
        "The quiz may be cancelled.",
        "If the quiz is cancelled, we will notify students.",
        "如遇暴雨，测验可能取消。",
        "The quiz will not be postponed.",
        "The class will be held on December 28.",
        "Equipment reservation for Quiz 1 on December 28.",
        "答疑时间已改至12月28日。",
    ],
)
def test_unrelated_change_does_not_cancel_the_heading(extra):
    items, changes = _entries(("Quiz 1", "Quiz 1 on December 27. " + extra, 12))
    assert items == [("Quiz 1", 27)]
    assert not changes


@pytest.mark.parametrize(
    "body",
    [
        "December 27, Quiz 1. December 28, Quiz 2.",
        "Quiz 1 and Quiz 2 on December 27 and December 28.",
        "Quiz 1 and Quiz 2 on December 27 and December 28, respectively.",
    ],
)
def test_both_days_in_one_notice(body):
    items, _ = _entries(("Quiz Schedule", body, 12))
    assert items == [("Quiz Schedule · Quiz 1", 27), ("Quiz Schedule · Quiz 2", 28)]


def test_original_day_cannot_be_reused_for_a_different_number():
    _, changes = _entries(
        ("Quiz Schedule", "Quiz 1 originally on December 27. Quiz 2 moved to December 29.", 12)
    )
    [change] = changes
    assert change.old_date is None and change.new_date == date(2026, 12, 29)


def test_singular_cancellation_cannot_remove_both_numbered_events():
    items, changes = _entries(
        ("Quiz 1 and Quiz 2", "Quiz 1 and Quiz 2 on December 27. The quiz is cancelled.", 12)
    )
    assert items == [("Quiz 1", 27), ("Quiz 2", 27)] and not changes


def test_expired_changes_do_not_repeat_but_indefinite_postponements_still_show():
    items, changes = _entries(
        ("Quiz 1", "Quiz 1 on December 12 was cancelled.", 10),
        ("Quiz 2", "Quiz 2 was moved from December 13 to December 14.", 10),
        ("Quiz 3", "Quiz 3 on December 13 is postponed until further notice.", 10),
    )
    assert not items
    [change] = changes
    assert change.title == "Quiz 3" and not change.new_date


@pytest.mark.parametrize(
    "body",
    [
        "Please note the following information:\n\n1. Date:\n**Saturday, December 19, 2026**\n\n2. Time:\n3:00 PM – 5:00 PM",
        "Date:\nSat. December 19, 2026",
        "Saturday, December 19, 2026",
        "日期：\n星期六，12月19日",
        "日期：\n12月19日（周六）",
    ],
)
def test_weekday_in_a_separate_exam_date_field(body):
    notice = {"title": "Final Exam Reminder", "body": body, "posted_on": "December 18, 2026"}
    course = Course("_1_1", "TST1001")
    [event] = parse_announcement_due_items([notice], course, today=date(2026, 12, 26))
    assert event.kind == "exam" and event.due_date == date(2026, 12, 19)
    assert not parse_announcement_due_items([notice], course, today=date(2026, 12, 27))


@pytest.mark.parametrize(
    "label", ["Registration deadline", "Quiz 1 grades", "请假截止时间", "Scores", "Review"]
)
@pytest.mark.parametrize("day", ["Saturday, December 19, 2026", "December 19, 2026"])
def test_excluded_label_owns_its_date_on_the_next_line(label, day):
    items, _ = _entries(("Quiz 1", f"{label}:\n{day}\nDate:\nSunday, December 27, 2026", 12))
    assert items == [("Quiz 1", 27)]


def test_weekday_date_first_keeps_the_number_from_the_line():
    items, _ = _entries(
        ("Quiz schedule", "Sunday, December 27: Quiz 2.\nMonday, December 28: Quiz 1.", 12)
    )
    assert items == [("Quiz schedule · Quiz 2", 27), ("Quiz schedule · Quiz 1", 28)]


# 变更后的旧场次保护

_DAY = date(2098, 4, 27)
_NOTICE = "Quiz 1 on April 27, 2098."
_CANCEL = "Quiz 1 on April 27, 2098 has been cancelled."


def _quiz_notice(body, selected, title="Quiz 1"):
    return {
        "posted_to": selected.title,
        "posted_on": "March 10, 2098",
        "title": title,
        "body_markdown": body,
    }


@pytest.fixture(params=["due", "run"])
def notices(request, courses, tmp_path, monkeypatch, cli):
    course = courses[0]
    source = Mock()
    monkeypatch.setattr(scraper, "scrape_announcement_entries", source)

    def entry(body, selected=course, title="Quiz 1"):
        return _quiz_notice(body, selected, title)

    def run(first, retry=None):
        source.side_effect = [first, first if retry is None else retry]
        result = cli(["--json", request.param, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        doc = result.json()
        items = doc["items" if request.param == "due" else "due_items"]
        return doc, items

    path = tmp_path / "due.md"
    doc, items = run([entry(_NOTICE)])
    assert doc["due_complete"] and len(items) == 1
    assert items[0]["due_date"] == "2098-04-27"
    assert all("event_changes" not in row for row in doc["due_coverage"])
    path.write_text(path.read_text(encoding="utf-8") + "\n个人笔记\n", encoding="utf-8")
    return entry, run, path


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("17:00. Due December 28, 2098 at 19:00", [("27", "17:00"), ("28", "19:00")]),
        ("17:00. Due December 27, 2098 at 19:00", [("27", "17:00"), ("27", "19:00")]),
        ("17:00:30", [("27", "17:00:30")]),
    ],
)
def test_global_recheck_preserves_notice_candidates(notices, courses, original, expected):
    """另一门课触发的公告复查不能悄悄丢掉首读的截止冲突或秒级信息。"""
    entry, run, path = notices
    trigger = entry(_NOTICE)
    other = courses[1]
    assert run([trigger, entry("Hello", other, "Welcome")])[0]["due_complete"]
    raw = path.parent / other.slug / "announcements.md"
    files = [path, raw] if raw.exists() else [path]
    before = [file_snapshot(p) for p in files]
    first = entry(f"Due December 27, 2098 at {original}.", other, "Assignment 2")
    reduced = dict(first, body_markdown="Due December 27, 2098 at 17:00.")
    data, items = run([first], [trigger, reduced])
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    a, b = data["due_coverage"]
    assert a["announcement_ok"] and not b["announcement_ok"] and b["announcement_rechecks"] == 1
    [item] = [i for i in items if i["course_id"] == other.bb_id]
    assert item["date_conflict"] == (len(expected) > 1)
    assert [(e["date"][-2:], e["time"]) for e in item["deadline_evidence"]] == expected
    assert [file_snapshot(p) for p in files] == before


@pytest.mark.parametrize("recheck", [False, True])
def test_explicit_cancellation_retires_only_the_matching_event(notices, recheck):
    entry, run, path = notices
    result = [entry(_CANCEL), entry(_CANCEL)]
    doc, items = run([] if recheck else result, result)
    assert doc["due_complete"] and not items
    first, second = doc["due_coverage"]
    assert first["announcement_rechecks"] == int(recheck)
    assert "event_changes" not in second
    [change] = first["event_changes"]
    assert change["kind"] == "quiz" and change["title"] == "Quiz 1"
    assert change["cancelled"] and change["old_date"] == "2098-04-27"
    assert not change["new_date"] and "cancelled" in change["text"]
    text = path.read_text(encoding="utf-8")
    assert "个人笔记" in text and "已取消" in text and "2098-04-27" in text
    assert "cancelled" in text and "- [ ] **" not in text
    before = file_snapshot(path)
    repeated, items = run(result)
    assert not items and repeated["due_file_status"] == "unchanged"
    assert repeated["due_coverage"][0]["event_changes"] == [change]
    assert file_snapshot(path) == before


def test_rescheduled_event_publishes_evidence_and_replaces_the_original_day(notices):
    entry, run, path = notices
    new = entry("Quiz 1 has been moved from April 27, 2098 to April 28, 2098.")
    doc, items = run([new])
    assert doc["due_complete"]
    [item] = items
    assert item["due_date"] == "2098-04-28"
    [change] = doc["due_coverage"][0]["event_changes"]
    assert not change["cancelled"] and "moved" in change["text"]
    assert (change["old_date"], change["new_date"]) == ("2098-04-27", "2098-04-28")
    text = path.read_text(encoding="utf-8")
    assert "- [ ] **2098-04-28**" in text and "- [ ] **2098-04-27**" not in text
    assert "moved" in text and "个人笔记" in text


@pytest.mark.parametrize("case", ["day", "undated", "course", "number", "postponed"])
def test_uncertain_notice_keeps_old_file_and_triggers_one_recheck(notices, courses, case):
    entry, run, path = notices
    before = file_snapshot(path)
    incoming = {
        "day": entry(_CANCEL.replace("27", "28")),
        "undated": entry("Quiz 1 is cancelled."),
        "course": entry(_CANCEL, courses[1]),
        "number": entry(_CANCEL.replace("Quiz 1", "Quiz 2"), title="Quiz 2"),
        "postponed": entry("Quiz 1 on April 27, 2098 has been postponed until further notice."),
    }[case]
    data, _ = run([incoming])
    assert data["due_file_status"] == "skipped_incomplete"
    check = data["due_coverage"][0]
    assert check["announcement_rechecks"] == 1 and not check["announcement_ok"]
    assert file_snapshot(path) == before


@pytest.mark.parametrize(
    "case",
    [
        "same-day",
        "different-days",
        "active",
        "other-kind",
        "assignment-alias",
        "conflict",
        "unconfirmed",
        "no-quote",
        "valid",
    ],
)
def test_cancellation_credit_cannot_cover_another_missing_row(tmp_path, courses, case):
    from bb_sync.blackboard.models import EventChange

    course = courses[0]
    path = tmp_path / "due.md"
    old = DueItem(
        course.bb_id,
        course.code,
        course.title,
        "Quiz 1",
        _DAY,
        kind="quiz",
        sources=("announcement",),
    )
    other = replace(old, due_date=_DAY.replace(day=28))
    change = EventChange("quiz", "Quiz 1", _DAY, None, _CANCEL, True)
    changes = [change]
    original = [old]
    active = []
    if case == "same-day":
        original.append(old)
    elif case in ("different-days", "active", "valid"):
        original.append(other)
        if case == "active":
            active.append(old)
        if case == "valid":
            active.append(other)
    elif case == "other-kind":
        changes = [replace(change, kind="exam")]
    elif case == "assignment-alias":
        original = [replace(old, title="HW1")]
        changes = [replace(change, title="Assignment 1")]
    elif case == "conflict":
        changes.append(replace(change, cancelled=False, new_date=other.due_date))
    elif case == "unconfirmed":
        changes = [replace(change, cancelled=False)]
    elif case == "no-quote":
        changes = [replace(change, text=" ")]
    assert due.write_due_markdown(path, courses, original, today=_DAY)
    before = file_snapshot(path)
    status = due.update_due_markdown(
        path, courses, active, today=_DAY, event_changes={course.bb_id: changes}
    )
    if case == "valid":
        assert status == DueFileStatus.WRITTEN
        assert "- [ ] **2098-04-28**" in path.read_text(encoding="utf-8")
    else:
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before


# 区分实际取消、否定与其他活动的变更


@pytest.mark.parametrize(
    "body",
    [
        "Quiz 1 on April 27, 2098 will go ahead despite the cancellation of the lecture.",
        "Quiz 1 on April 27, 2098 will proceed as scheduled even though the lecture was cancelled.",
        "Quiz 1 will be held on April 27, 2098 in place of the cancelled lecture.",
        "Quiz 1 is on April 27, 2098, but the optional tutorial has been cancelled.",
        "Quiz 1 on April 27, 2098 is not being cancelled.",
        "Quiz 1 on April 27, 2098 will not be called off.",
        "Quiz 1 on April 27, 2098 may be cancelled if it rains.",
        "Quiz 1 on April 27, 2098 will be held as originally scheduled.",
        "Quiz 1 on April 27, 2098 has been moved to Room 201.",
        "Quiz 1 on April 27, 2098 has been moved to LT-2.",
        "Quiz 1 on April 27, 2098 will not be held in Room 201. Please come to Room 101.",
        "Quiz 1 on April 27, 2098 will not take place online.",
        "Quiz 1 on April 27, 2098 will go ahead. The lecture on Quiz 1 is cancelled.",
        "Quiz 1 on April 27, 2098. The quiz may be moved to April 28, 2098.",
        "Quiz 1 on April 27, 2098. The quiz has not been moved to April 28, 2098.",
        "Quiz 1 on April 27, 2098 has been rescheduled to 2 PM.",
        "Quiz 1 on April 27, 2098. Please note that the time has changed to 2 PM.",
        "Quiz 1 on April 27, 2098. The bus service has been cancelled.",
        "Quiz 1 on April 27, 2098. The cancellation of the seminar has been confirmed.",
        "Quiz 1 on April 27, 2098. The study group is postponed until further notice.",
    ],
)
def test_keep_real_quiz_after_repeated_sync(notices, body):
    entry, run, path = notices
    run([entry("Quiz 1 on April 27, 2098.")])  # 将夹具附加的个人笔记纳入基线。
    before = file_snapshot(path)
    for _ in range(2):
        doc, items = run([entry(body)])
        assert doc["due_complete"] and doc["due_file_status"] == "unchanged"
        [item] = items
        assert item["title"] == "Quiz 1" and item["due_date"] == _DAY.isoformat()
        check = doc["due_coverage"][0]
        assert "event_changes" not in check and not check["announcement_rechecks"]
        assert file_snapshot(path) == before


def _parse_change(body, title="期末考试"):
    changes = []
    items = parse_announcement_due_items(
        [{"title": title, "body": body, "posted_on": "April 10, 2098"}],
        Course("_12_1", "TST1001"),
        today=_DAY,
        changes=changes,
    )
    return [item.due_date for item in items], changes


@pytest.mark.parametrize(
    "body",
    [
        "4月27日的期末考试不会被取消。",
        "期末考试定于4月27日举行，并非取消。",
        "期末考试将于4月27日照常举行，讲座取消。",
        "期末考试将于4月27日举行，取消当天的讲座。",
        "期末考试将于4月27日举行，取消了当天下午的答疑。",
        "期末考试将于4月27日举行，取消原定于4月28日举行的讲座。",
        "期末考试将于4月27日举行，取消期末考试后的讲座。",
        "期末考试将于4月27日举行，取消当天的复习讲座。",
        "取消原定于4月28日的讲座，期末考试4月27日照常。",
        "取消当天的讲座，考试4月27日照常。",
        "取消当天的讲座，原定于4月27日的期末考试照常举行。",
        "期末考试将于4月27日举行，取消当天的期末考试复习课。",
        "期末考试将于4月27日举行，取消当天的考试报名。",
        "期末考试将于4月27日举行，取消校车服务。",
        "期末考试按原定计划于4月27日举行。",
        "期末考试定于4月27日，如遇暴雨可能取消。",
        "期末考试于4月27日举行，考场改为B201。",
        "期末考试于4月27日举行，时间调整为下午2点。",
        "期末考试于4月27日举行。校车服务已取消。",
        "期末考试于4月27日举行。取消校车服务。",
        "期末考试原定于4月27日举行，时间改为下午3点。",
        "期末考试于4月27日举行，改至B205。",
    ],
)
def test_keep_exam_day(body):
    assert _parse_change(body) == ([_DAY], [])


def test_unrelated_lecture_date_is_not_an_exam_cancellation():
    assert _parse_change("期末考试安排，取消原定于4月27日举行的讲座。") == ([], [])


@pytest.mark.parametrize(
    "body",
    [
        "期末考试原定4月27日，现已取消。",
        "4月27日的期末考试已取消。",
        "The final exam on April 27, 2098 has been cancelled due to bad weather.",
        "The final exam on April 27, 2098 will not be held.",
        "The final exam on April 27, 2098 has been called off.",
        "Cancellation of the final exam on April 27, 2098.",
        "We have cancelled the final exam on April 27, 2098.",
        "现已取消原定于4月27日举行的期末考试。",
        "现已取消原定于4月27日下午2点举行的期末考试。",
        "取消原定于4月27日14:00的期末考试。",
        "原定于4月27日举行的期末考试取消，讲座照常举行。",
        "期末考试原定于4月27日下午2点举行，现已取消。",
    ],
)
def test_definite_cancellation_is_still_reported(body):
    days, changes = _parse_change(body)
    assert not days
    [change] = changes
    assert change.cancelled and change.old_date == _DAY and not change.new_date


@pytest.mark.parametrize(
    "body",
    [
        "The final exam originally scheduled for April 27, 2098 will now take place on April 28, 2098.",
        "The final exam on April 27, 2098 has been moved to April 28, 2098 in Room 201.",
        "期末考试原定于4月27日，现改至4月28日。",
        "请忽略之前的通知，原定于4月27日的期末考试改至4月28日。",
    ],
)
def test_definite_reschedule_is_still_reported(body):
    days, changes = _parse_change(body)
    assert days == [_DAY.replace(day=28)]
    [change] = changes
    assert not change.cancelled and change.old_date == _DAY and change.new_date == days[0]


# 同名场次复查与延期提示


@pytest.fixture(params=["run", "due"])
def followup(request, tmp_path, courses, monkeypatch, cli):
    source = Mock()
    monkeypatch.setattr(scraper, "scrape_announcement_entries", source)

    def scan(body):
        source.reset_mock()
        source.return_value = [_quiz_notice(body, courses[0])]
        result = cli(["--json", request.param, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        return result

    return scan, tmp_path / "due.md", source


@pytest.mark.parametrize(
    ("revision", "complete"),
    [
        ("", False),
        ("Quiz 1 on April 29, 2098 is cancelled.", False),
        ("Quiz 1 on April 28, 2098 is cancelled.", True),
        ("Quiz 1 on April 28, 2098 has been moved to April 29, 2098.", True),
        ("Quiz 1 on April 30, 2098 has been moved to April 29, 2098.", False),
        (
            "Quiz 1 on April 28, 2098 is cancelled. "
            "Quiz 1 on April 28, 2098 has been moved to April 29, 2098.",
            False,
        ),
    ],
)
def test_checked_session_cannot_replace_missing_pending_session(followup, revision, complete):
    scan, path, source = followup
    first = "Quiz 1 on April 27, 2098. "
    assert scan(first + "Quiz 1 on April 28, 2098.").json()["due_complete"]
    text = path.read_text(encoding="utf-8").replace("- [ ] **2098-04-27", "- [x] **2098-04-27")
    assert "- [x] **2098-04-27" in text and "- [ ] **2098-04-28" in text
    path.write_text(text, encoding="utf-8")
    before = file_snapshot(path)
    result = scan(first + revision)
    assert result.json()["due_complete"] is complete
    assert source.call_count == (1 if complete else 2)
    if not complete:
        assert result.json()["due_file_status"] == "skipped_incomplete"
        assert file_snapshot(path) == before
        return
    updated = path.read_text(encoding="utf-8")
    assert "- [x] **2098-04-27" in updated and "- [ ] **2098-04-28" not in updated
    if "moved" in revision:
        assert "- [ ] **2098-04-29" in updated


@pytest.mark.parametrize(
    ("action", "message"),
    [
        ("postponed until further notice", "新日期待确认"),
        ("cancelled", "已取消"),
    ],
)
def test_empty_list_announces_change_in_terminal(followup, action, message):
    scan, path, _ = followup
    result = scan(f"Quiz 1 on April 27, 2098 has been {action}.")
    assert result.json()["due_complete"]
    assert "Congratulations" not in result.stderr
    assert "Quiz 1" in result.stderr and message in result.stderr
    assert message in path.read_text(encoding="utf-8")


# 仅公告来源的首次扫描


@pytest.fixture(params=["due", "run"])
def announcement_scan(request, cli, courses, monkeypatch, tmp_path, fixed_scan_day):
    """保留公告分发、解析、合并和写入，模拟同一批公告被返回两次。"""
    command = request.param
    path = tmp_path / "due.md"

    def invoke(title, body):
        notice = {
            "posted_to": courses[1].title,
            "posted_on": "November 25, 2026",
            "title": title,
            "body_markdown": body,
        }
        monkeypatch.setattr(
            scraper, "scrape_announcement_entries", lambda p: [notice, dict(notice)]
        )
        result = cli(["--json", command, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        assert data["due_complete"] and not data["date_conflicts"]
        items = data["items" if command == "due" else "due_items"]
        assert all(
            i["course_id"] == courses[1].bb_id and i["sources"] == ["announcement"] for i in items
        )
        return items, data["due_file_status"]

    return invoke, path


@pytest.mark.parametrize(
    ("title", "body", "clock"),
    [
        ("期末论文", "请在2026年12月27日23:59前通过VeriGuide提交电子版。", "23:59"),
        (
            "Final Paper",
            "Please submit your final paper via VeriGuide by December 27, 2026, 11:59 PM.",
            "23:59",
        ),
        ("Project 1", "Please upload your code by 23:59 on December 27, 2026.", "23:59"),
        (
            "Reminder",
            "Please upload your completed work via VeriGuide by December 27, 2026 at 19:00.",
            "19:00",
        ),
    ],
)
def test_assignment_from_announcement_alone(announcement_scan, title, body, clock):
    invoke, path = announcement_scan
    [item], _ = invoke(title, body)
    assert item["kind"] == "assignment"
    assert (item["due_date"], item["due_time"]) == ("2026-12-27", clock)
    [stamp] = item["deadline_evidence"]
    text = path.read_text(encoding="utf-8")
    original = body.rstrip(".。")
    assert stamp["source"] == "announcement" and original in stamp["text"]
    assert original in text and text.count("\n- [ ] **") == 1
    [row] = [s for s in text.splitlines() if s.startswith("- [ ] **")]
    assert "2026-12-27" in row and clock in row and item["title"] in row
    if title == "Reminder":
        assert item["needs_review"] and item["review_reasons"] and "待核对" in text
    else:
        assert item["title"] == title and not item["needs_review"]
    assert invoke(title, body) == ([item], "unchanged")


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Assignment 1", "No need to submit this assignment by December 27, 2026."),
        ("期末论文", "例如，请在2026年12月27日23:59前通过VeriGuide提交电子版。"),
        ("Assignment 2 Solutions", "Please submit Assignment 2 by December 27, 2026."),
    ],
)
def test_excluded_notices_do_not_create_due_rows(announcement_scan, title, body):
    invoke, path = announcement_scan
    items, _ = invoke(title, body)
    assert not items
    assert "\n- [ ] **" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        ("Quiz Schedule", "Quiz 1 on December 1, 2026. Quiz 2 on December 28, 2026.", {2: 28}),
        (
            "Quiz Schedule",
            "Quiz 1 on December 27, 2026. Quiz 2 on December 28, 2026.",
            {1: 27, 2: 28},
        ),
        ("Quiz 1 and Quiz 2", "Both quizzes will be held on December 27, 2026.", {1: 27, 2: 27}),
    ],
)
def test_each_quiz_has_its_own_date_and_checkbox(announcement_scan, title, body, expected):
    invoke, path = announcement_scan
    items, _ = invoke(title, body)
    text = path.read_text(encoding="utf-8")
    rows = [s for s in text.splitlines() if s.startswith("- [ ] **")]
    assert len(rows) == len(items) == len(expected)
    for number, day in expected.items():
        label = f"Quiz {number}"
        [item] = [i for i in items if label in i["title"]]
        assert item["kind"] == "quiz" and item["due_date"] == f"2026-12-{day}"
        [row] = [r for r in rows if label in r]
        assert item["due_date"] in row
        marked = text.replace(row, row.replace("[ ]", "[x]", 1), 1)
        path.write_text(marked, encoding="utf-8")
        assert invoke(title, body) == (items, "unchanged")
        assert path.read_text(encoding="utf-8") == marked


# 学生交付与教师资料的命令行核对


@pytest.mark.parametrize(
    ("title", "body", "label", "day", "clock"),
    [
        (
            "Assignment 1 Solutions and Assignment 2 Released",
            "Assignment 1 solutions are attached. Assignment 2 is due December 28, 2026 at 17:00.",
            "Assignment 2",
            "2026-12-28",
            "17:00",
        ),
        (
            "Assignment 2: Submission Template",
            "Assignment 2 is due December 28, 2026 at 17:00.",
            "Assignment 2",
            "2026-12-28",
            "17:00",
        ),
        (
            "Assignment 1",
            "Please submit your solutions to Assignment 1 by December 29, 2026 at 17:00.",
            "Assignment 1",
            "2026-12-29",
            "17:00",
        ),
        (
            "Assignment 1",
            "Upload the PDF to Blackboard. No need to submit a hard copy. "
            "Deadline: December 27, 2026 at 16:00.",
            "Assignment 1",
            "2026-12-27",
            "16:00",
        ),
        (
            "Assignment 1",
            "Assignment 1 is not due until December 29, 2026 at 17:00.",
            "Assignment 1",
            "2026-12-29",
            "17:00",
        ),
    ],
    ids=["mixed-title", "template", "student-solutions", "pdf-only", "not-due-until"],
)
def test_required_submission_in_notice(announcement_scan, title, body, label, day, clock):
    invoke, path = announcement_scan
    items, status = invoke(title, body)
    assert status == "written" and len(items) == 1
    [item] = items
    assert item["kind"] == "assignment" and not item["needs_review"]
    assert (item["title"], item["due_date"], item["due_time"]) == (label, day, clock)
    [stamp] = item["deadline_evidence"]
    assert (stamp["source"], stamp["date"], stamp["time"]) == ("announcement", day, clock)
    text = path.read_text(encoding="utf-8")
    assert stamp["text"] and stamp["text"] in text
    [row] = [line for line in text.splitlines() if line.startswith("- [ ] **")]
    assert label in row and day in row and clock in row
    assert not any("hard copy" in step for step in item["deliverables"])


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Assignment 1", "We will upload the solutions to Assignment 1 by December 29, 2026."),
        (
            "Assignment 2: Submission Template",
            "We will upload the template on December 28, 2026 at 17:00.",
        ),
        ("Assignment 1", "No need to submit a hard copy. Deadline: December 27, 2026 at 16:00."),
        ("Assignment 1", "Assignment 1 is not due on December 29, 2026 at 17:00."),
    ],
    ids=["teacher-solutions", "template-only", "waived-only", "not-due-on"],
)
def test_notice_without_required_submission(announcement_scan, title, body):
    invoke, path = announcement_scan
    items, _ = invoke(title, body)
    assert not items
    assert "\n- [ ] **" not in path.read_text(encoding="utf-8")


def _first_scan(cli, command, tmp_path, monkeypatch, entry):
    def content(page, course, **kwargs):
        return ContentScan(entries=[entry] if course.bb_id == entry.course_id else [], pages=1)

    monkeypatch.setattr(service.content, "scan_content_tree", content)
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert data["due_complete"] and data["due_file_status"] == "written"
    items = data["items" if command == "due" else "due_items"]
    assert len(items) == 1
    [item] = items
    assert item["content_id"] == entry.content_id and item["course_id"] == entry.course_id
    text = (tmp_path / "due.md").read_text(encoding="utf-8")
    assert text.count("\n- [ ] **") == 1 and entry.title in text
    return data, item, text, result.stderr


@pytest.mark.parametrize(
    "start",
    [
        "，12月27日",
        ", 2026年12月27日",
        "， 2026-12-27 ",
        ", 12/27/2026 ",
        "，请于12月27日",
    ],
)
def test_numeric_deadline_after_unrelated_change(announcement_scan, start):
    invoke, path = announcement_scan
    [item], _ = invoke("通知", f"讲座延期至12月30日{start}17:00前请提交作业1。")
    assert item["title"] == "作业1"
    assert (item["due_date"], item["due_time"]) == ("2026-12-27", "17:00")
    [stamp] = item["deadline_evidence"]
    assert "17:00" in stamp["text"] and "讲座" not in stamp["text"]
    text = path.read_text(encoding="utf-8")
    assert "2026-12-27" in text and "2026-12-30" not in text


@pytest.mark.parametrize("clock", ["at 17:00", "5:00 PM"])
def test_unrelated_change_after_english_date_keeps_year_and_clock(announcement_scan, clock):
    invoke, _ = announcement_scan
    original = f"Please submit Assignment 1 by Dec. 27, 2027, {clock}"
    [item], _ = invoke("Reminder", f"{original}, the lecture has been moved to Dec. 30, 2027.")
    assert (item["due_date"], item["due_time"]) == ("2027-12-27", "17:00")
    [stamp] = item["deadline_evidence"]
    assert original in stamp["text"] and "lecture" not in stamp["text"]


@pytest.mark.parametrize(
    "body",
    [
        "讲座延期至12月30日，12月27日17:00的场次取消。",
        "讲座延期至12月30日，12月27日17:00前无需提交作业1。",
        "The lecture has been moved to Dec. 30, 2026, 5:00 PM.",
    ],
)
def test_unrelated_change_without_delivery_stays_empty(announcement_scan, body):
    invoke, _ = announcement_scan
    items, _ = invoke("作业1", body)
    assert not items


@pytest.mark.parametrize("command", ["due", "run"])
def test_lecture_change_before_two_content_deadlines(
    cli, command, tmp_path, monkeypatch, courses, fixed_scan_day
):
    body = "讲座延期至12月30日，12月27日17:00前请上传电子版，12月28日18:00前提交纸质版。"
    entry = ContentEntry(courses[1].bb_id, "_20_1", "期末论文", body, "")
    _, item, text, _ = _first_scan(cli, command, tmp_path, monkeypatch, entry)
    assert item["sources"] == ["content"]
    first, second = item["deadline_evidence"]
    assert (first["date"], first["time"]) == ("2026-12-27", "17:00")
    assert (second["date"], second["time"]) == ("2026-12-28", "18:00")
    assert "电子版" in first["text"] and "纸质版" in second["text"]
    assert "讲座" not in first["text"] + second["text"]
    assert "17:00" in text and "18:00" in text and "2026-12-30" not in text


@pytest.mark.parametrize("command", ["due", "run"])
def test_numbered_submission_section_after_references(cli, command, tmp_path, monkeypatch, courses):
    step = "请于2026年12月27日前提交电子版"
    body = f"参考文献\n[1] 文献甲。\n三、提交要求\n{step}。"
    entry = ContentEntry(courses[1].bb_id, "_20_1", "期末论文", body, "")
    _, item, text, _ = _first_scan(cli, command, tmp_path, monkeypatch, entry)
    assert item["provider"] == "content" and item["sources"] == ["content"]
    assert item["due_date"] == "2026-12-27" and not item["needs_review"]
    assert item["deliverables"] == [step]
    assert "2026-12-27" in text and f"  - [ ] {step}" in text


@pytest.mark.parametrize("command", ["due", "run"])
def test_not_due_until_requires_detail_on_conflict(
    cli, command, tmp_path, monkeypatch, courses, native_deadlines
):
    columns, detail = native_deadlines
    [column] = columns.return_value
    columns.return_value = [
        replace(column, due_at=column.due_at.replace(day=29), raw="2026-12-29T15:59:00.000Z")
    ]
    grade = DeadlineEvidence("grades", date(2026, 12, 29), "Due: Dec 29, 2026")
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: [("Assignment 1", grade)] if c == courses[0] else [],
    )
    detail.return_value = DeadlineEvidence(
        "detail", date(2026, 12, 27), "Dec 27, 2026 17:00", "17:00"
    )
    body = "Assignment 1 is not due until December 27, 2026 at 17:00."
    entry = replace(native_assignment(courses[0]), body_text=body)
    data, item, text, stderr = _first_scan(cli, command, tmp_path, monkeypatch, entry)
    assert columns.call_count == detail.call_count == 1
    coverage = data["due_coverage"][0]
    assert coverage["columns_used"] == 0 and coverage["detail_pages"] == 1
    assert data["date_conflicts"] == 1 and item["date_conflict"] and item["needs_review"]
    assert item["due_date"] == "2026-12-27" and item["due_time"] is None
    assert {e["source"]: (e["date"], e["time"]) for e in item["deadline_evidence"]} == {
        "content": ("2026-12-27", "17:00"),
        "detail": ("2026-12-27", "17:00"),
        "grades": ("2026-12-29", None),
        "columns": ("2026-12-29", "23:59"),
    }
    assert "截止时间冲突" in stderr and "截止时间冲突" in text
    assert "2026-12-27 17:00" in text and "2026-12-29 23:59" in text


@pytest.mark.parametrize("command", ["due", "run"])
def test_consistent_deadline_still_skips_detail(
    cli, command, tmp_path, monkeypatch, courses, native_deadlines
):
    columns, detail = native_deadlines
    body = "Assignment 1 is due December 27, 2026 at 23:59."
    entry = replace(native_assignment(courses[0]), body_text=body)
    data, item, text, _ = _first_scan(cli, command, tmp_path, monkeypatch, entry)
    detail.assert_not_called()
    columns.assert_called_once()
    coverage = data["due_coverage"][0]
    assert coverage["columns_used"] == 1 and coverage["detail_pages"] == 0
    assert not data["date_conflicts"] and not item["needs_review"]
    assert item["due_date"] == "2026-12-27" and item["due_time"] == "23:59"
    assert "23:59" in text and "截止时间冲突" not in text


# 混合公告的勾选与重复同步

_TITLE = "Quiz 1 and Quiz 2"
_PAIR = "Quiz 1 and Quiz 2 will be held on December 27 and December 28, respectively."


def _mark(path, label):
    text = path.read_text(encoding="utf-8")
    [row] = [r for r in text.splitlines() if r.startswith("- [ ] **") and label in r]
    path.write_text(text.replace(row, row.replace("[ ]", "[x]", 1), 1), encoding="utf-8")


def _stable(announcement_scan, title, body):
    """重扫后检查输出稳定，同时排除通过不完整扫描保留原文件的情况。"""
    invoke, path = announcement_scan
    items, status = invoke(title, body)
    assert status in ("written", "unchanged")
    rows = [r for r in path.read_text(encoding="utf-8").splitlines() if r.startswith("- [")]
    assert len(rows) == len(items)
    before = file_snapshot(path)
    assert invoke(title, body) == (items, "unchanged")
    assert file_snapshot(path) == before
    return items, rows


@pytest.mark.parametrize("marked", ["Quiz 1", "Quiz 2"])
@pytest.mark.parametrize(
    ("body", "assignment"),
    [
        (_PAIR, False),
        (_PAIR + " Registration deadline: December 26.", False),
        (_PAIR + " The scores for Quiz 1 will be released on December 30.", False),
        (_PAIR + " Please submit Assignment 1 by December 29 at 17:00.", True),
        ("December 27, 2026: Quiz 1. December 28, 2026: Quiz 2.", False),
        (
            "Quiz 1 on December 27. The registration deadline for Quiz 2 is December 26. "
            "Quiz 2 will be held on December 28. Please submit Assignment 1 by December 29 at 17:00.",
            True,
        ),
    ],
    ids=["original", "registration", "scores", "assignment", "date-first", "mixed"],
)
def test_changed_notice_keeps_each_checked_quiz_on_its_own_day(
    announcement_scan, marked, body, assignment
):
    invoke, path = announcement_scan
    initial, _ = invoke(_TITLE, _PAIR)
    assert len(initial) == 2
    _mark(path, marked)

    items, rows = _stable(announcement_scan, _TITLE, body)
    assert len(items) == 2 + int(assignment)
    for label, day in (("Quiz 1", "2026-12-27"), ("Quiz 2", "2026-12-28")):
        [quiz] = [t for t in items if t["kind"] == "quiz" and label in t["title"]]
        assert quiz["due_date"] == day
        [row] = [r for r in rows if label in r]
        assert day in row and row.startswith("- [x]") == (label == marked)
    if assignment:
        [task] = [t for t in items if t["kind"] == "assignment"]
        assert "Assignment 1" in task["title"]
        assert (task["due_date"], task["due_time"]) == ("2026-12-29", "17:00")
        [row] = [r for r in rows if task["title"] in r]
        assert row.startswith("- [ ]") and "2026-12-29" in row and "17:00" in row


@pytest.mark.parametrize("checked", [True, False])
@pytest.mark.parametrize(
    "revision",
    [
        "Quiz 1 on December 27 has been moved to December 28.",
        "Quiz 1 was originally scheduled for December 27. It will now be held on December 28.",
        "Quiz 1 has been rescheduled from December 27 to December 28.",
    ],
    ids=["moved", "originally", "from-to"],
)
def test_rescheduled_quiz_replaces_original_date_without_marking_the_new_day(
    announcement_scan, revision, checked
):
    invoke, path = announcement_scan
    invoke("Quiz 1", "Quiz 1 on December 27.")
    if checked:
        _mark(path, "Quiz 1")
    items, rows = _stable(announcement_scan, "Quiz 1", revision)
    [item] = items
    assert item["kind"] == "quiz" and item["due_date"] == "2026-12-28"
    [row] = rows
    assert row.startswith("- [ ] **2026-12-28**") and "Quiz 1" in row


@pytest.mark.parametrize("title", ["Quiz 1", "Quiz Schedule"])
@pytest.mark.parametrize("sibling", [False, True])
def test_cancelled_quiz_is_not_an_upcoming_event_on_first_scan(announcement_scan, title, sibling):
    body = "Quiz 1 on December 27 has been cancelled."
    if sibling:
        body += " Quiz 2 will be held on December 28."
    items, rows = _stable(announcement_scan, title, body)
    assert len(items) == int(sibling)
    if sibling:
        [item] = items
        assert item["kind"] == "quiz" and "Quiz 2" in item["title"]
        assert item["due_date"] == "2026-12-28" and "Quiz 2" in rows[0]


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("期末考试", "原定4月27日的期末考试取消，改为4月28日举行。"),
        ("通知", "原定4月27日举行的期末考试已取消，现改至4月28日。"),
        ("通知", "取消原定于4月27日举行的期末考试，改为4月28日举行。"),
        ("通知", "取消原定4月27日的期末考试。现改为4月28日举行。"),
        ("通知", "现已取消原定于4月27日举行的期末考试，改为4月28日举行。"),
        ("期末考试", "期末考试原定于4月27日，现已取消，改为4月28日下午2点举行。"),
        (
            "Final Exam",
            "The final exam scheduled for April 27 has been cancelled and will now take place on April 28.",
        ),
        (
            "Exam notice",
            "The final exam on April 27 was canceled and will now be held on April 28 in Room 201.",
        ),
        ("Quiz 1", "Quiz 1 on April 27 was cancelled and rescheduled for April 28, 2098."),
        (
            "Quiz 1",
            "Quiz 1 on April 27 has been called off, but will now take place on April 28 at 2 pm.",
        ),
    ],
)
def test_event_withdraws_only_original_date(title, body):
    """撤回旧安排后省略主语，确认的是同一场次的一次改期。"""
    days, changes = _parse_change(body, title)
    assert days == [_DAY.replace(day=28)]
    [change] = changes
    assert change.title == title
    assert change.kind == ("quiz" if title == "Quiz 1" else "exam")
    assert not change.cancelled and (change.old_date, change.new_date) == (_DAY, days[0])
    assert change.text.rstrip("。.") == body.rstrip("。.")


@pytest.mark.parametrize(
    "body",
    [
        "原定4月27日的期末考试取消，讲座改为4月28日举行。",
        "原定于4月27日的期末考试取消，改为4月28日举行讲座。",
        "原定于4月27日的期末考试取消，改为线上答疑，4月28日开始。",
        "原定于4月27日的期末考试取消，不会改为4月28日举行。",
        "The final exam on April 27 is cancelled and will not be moved to April 28.",
        "The final exam on April 27 is cancelled and the lecture will now take place on April 28.",
        "The final exam on April 27 was cancelled and moved online on April 28.",
    ],
)
def test_cancelled_exam_does_not_borrow_later_date(body):
    days, changes = _parse_change(body)
    assert not days
    [change] = changes
    assert change.cancelled and change.old_date == _DAY and not change.new_date


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("原定4月27日的讲座取消，改为4月28日举行。", []),
        ("取消原定于4月27日举行的讲座，改为4月28日举行。", []),
        ("The lecture on April 27 was cancelled and moved to April 28.", []),
        ("期末考试报名取消，改为4月28日进行。", []),
        ("期末考试将于4月27日举行，若下雨可能取消并改为4月28日。", [_DAY]),
        ("The final exam on April 27 may be cancelled and moved to April 28.", [_DAY]),
        ("The final exam on April 27 has not been cancelled or moved to April 28.", [_DAY]),
    ],
)
def test_shared_predicate_requires_a_definite_event_change(body, expected):
    assert _parse_change(body) == (expected, [])


@pytest.mark.parametrize("reverse", [False, True])
def test_cancel_then_reschedule_preserves_sibling_quiz(reverse):
    rows = [
        ("Quiz 1", "Quiz 1 on December 27.", 10),
        ("Quiz 2", "Quiz 2 on December 27.", 10),
        ("Quiz 1 Update", "Quiz 1 on December 27 was cancelled and moved to December 28.", 11),
    ]
    items, changes = _entries(*(reversed(rows) if reverse else rows))
    assert sorted(items) == [("Quiz 1", 28), ("Quiz 2", 27)]
    [change] = changes
    assert change.title == "Quiz 1" and not change.cancelled
    assert change.old_date == date(2026, 12, 27) and change.new_date == date(2026, 12, 28)


@pytest.mark.parametrize(
    "body",
    [
        "原定4月27日的期末考试取消。现改为4月28日举行。",
        "原定4月27日的期末考试取消，改为4月28日（周一）上午 9:00 举行。",
        "期末考试原定于4月27日，已取消，改至4月28日9:00-11:00举行，地点为教学楼A201。",
        "期末考试原定于4月27日，已取消，改为4月28日举行，请大家复习。",
        "The final exam on April 27 was cancelled. It will now take place on April 28.",
        "The final exam on April 27 was cancelled and rescheduled for April 28 from 2 PM to 4 PM in Room 201.",
    ],
)
def test_replacement_keeps_schedule_details(body):
    days, changes = _parse_change(body)
    assert days == [_DAY.replace(day=28)]
    [change] = changes
    assert change.old_date == _DAY and change.new_date == days[0] and not change.cancelled
    assert "27" in change.text and "28" in change.text


@pytest.mark.parametrize(
    "body",
    [
        "原定4月27日的期末考试取消。讲座改为4月28日举行。",
        "The final exam on April 27 was cancelled. The lecture will now take place on April 28.",
        "The final exam on April 27 was cancelled and will now take place on April 28 if possible.",
        "原定4月27日的期末考试取消，改为4月28日或4月29日举行。",
    ],
)
def test_no_confirmed_replacement_from_another_activity_or_options(body):
    days, changes = _parse_change(body)
    assert _DAY.replace(day=28) not in days and _DAY.replace(day=29) not in days
    assert all(not change.new_date for change in changes)


@pytest.mark.parametrize(
    ("withdrawn", "replacement", "removed"),
    [
        ("第二次测验", "第三次测验", "通知 · 第二次测验"),
        ("第二次测验", "参加期末考试", "通知 · 第二次测验"),
        ("期末考试", "12月28日补考", "通知"),
    ],
)
def test_replacement_name_cannot_become_the_cancellation_target(withdrawn, replacement, removed):
    """同日另有待办。后半句提到的测验、考试或补考不属于取消对象。"""
    first = "第二次测验将于12月27日举行。第三次测验将于12月27日举行。期末考试将于12月27日举行。期末考试补考将于12月27日举行。"
    update = f"原定12月27日的{withdrawn}取消，改为{replacement}。"
    changes = []
    items = parse_announcement_due_items(
        [
            {"title": "通知", "body": first, "posted_on": "December 10, 2026"},
            {"title": "通知", "body": update, "posted_on": "December 11, 2026"},
        ],
        Course("_11_1", "TST1001"),
        today=date(2026, 12, 25),
        changes=changes,
    )
    [change] = changes
    assert change.cancelled and change.title == removed and change.old_date == date(2026, 12, 27)
    expected = {"通知 · 第二次测验", "通知 · 第三次测验", "通知", "通知 · 补考"} - {removed}
    assert {i.title for i in items} == expected
    assert all(i.due_date == date(2026, 12, 27) for i in items)


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("期末考试", "原定12月27日的期末考试取消，改为12月28日举行。期中考试改到12月29日举行。"),
        ("通知", "期中考试改到12月29日举行。原定12月27日的期末考试取消，改为12月28日举行。"),
        (
            "Exam update",
            "The final exam on December 27 was cancelled and moved to December 28. The midterm exam is moved to December 29.",
        ),
    ],
)
def test_two_distinct_exam_changes_in_one_notice(title, body):
    items, changes = _entries((title, body, 11), kind="exam")
    assert sorted(day for _, day in items) == [28, 29]
    assert len({name for name, _ in items}) == 2
    assert len(changes) == 2
    by_new = {c.new_date: c.old_date for c in changes}
    assert by_new == {date(2026, 12, 28): date(2026, 12, 27), date(2026, 12, 29): None}


@pytest.mark.parametrize(
    "update",
    [
        "Quiz 1 was cancelled and students will take Quiz 2 on December 28.",
        "Quiz 1 was cancelled and students will attend a lecture on December 28.",
    ],
)
def test_cancellation_does_not_borrow_the_other_sessions_date(update):
    items, changes = _entries(
        ("通知", "Quiz 1 on December 27. Quiz 1 on December 28.", 10),
        ("通知", update, 11),
    )
    [change] = changes
    assert change.title == "通知 · Quiz 1" and change.cancelled and not change.old_date
    assert sorted(items) == [("通知 · Quiz 1", 27), ("通知 · Quiz 1", 28)]


@pytest.mark.parametrize(
    "suffix",
    ["on December 28 (make-up).", "for the make-up session on December 28."],
)
def test_cancellation_retains_makeup_qualifier_after_verb(suffix):
    items, changes = _entries(
        ("通知", "Quiz 1 on December 28. Make-up Quiz 1 on December 28.", 10),
        ("通知", "Quiz 1 was cancelled " + suffix, 11),
    )
    [change] = changes
    assert change.cancelled and change.old_date == date(2026, 12, 28)
    assert change.title == "通知 · Quiz 1 · 补考"
    assert items == [("通知 · Quiz 1", 28)]
