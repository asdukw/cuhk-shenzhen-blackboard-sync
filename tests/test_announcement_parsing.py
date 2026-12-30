"""从公告中提取测验、考试和作业截止日期。"""

from __future__ import annotations


def test_parse_announcement_date_supports_common_formats() -> None:
    from datetime import date

    from bb_sync.blackboard.scraper import parse_announcement_date

    reference = date(2026, 9, 29)
    assert parse_announcement_date(
        "scheduled for Tuesday, October 13, 2026", reference=reference
    ) == date(2026, 10, 13)
    assert parse_announcement_date("moved to Oct.13", reference=reference) == date(2026, 10, 13)
    assert parse_announcement_date("on 13 November 2026", reference=reference) == date(2026, 11, 13)
    assert parse_announcement_date("2026年10月13日 9:00", reference=reference) == date(2026, 10, 13)
    assert parse_announcement_date("Due 10/13/26", reference=reference) == date(2026, 10, 13)
    assert parse_announcement_date("no date here", reference=reference) is None
    assert parse_announcement_date("Due 13/40/26", reference=reference) is None


def test_parse_announcement_due_items_keeps_only_dated_quiz() -> None:
    """只收录带近期日期的测验：资料/回顾类公告不能变成待办。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", title="MDS5020:Data Mining_L01")
    entries = [
        {
            "title": "In-Class Quiz-1 (Oct.13)",
            "posted_on": "Posted on: Tuesday, September 29, 2026 5:02:06 PM CST",
            "body_markdown": (
                "Dear Students,\n\n"
                "In-Class Quiz-1 is scheduled for **Tuesday, Octorber 13, 2026**.\n\n"
                "Please note that after the quiz ends at 9:20, return to the classroom."
            ),
        },
        {
            "title": "Week 4 Materials Uploaded",
            "posted_on": "Posted on: Tuesday, September 29, 2026 9:02:16 AM CST",
            "body_markdown": (
                "The submission of the Assignment 1 deadline to **11:59 PM on October 11**, "
                "and review the questions in **coding_quiz-1.zip on**Blackboard."
            ),
        },
        {
            "title": "Quiz 3 details",
            "posted_on": "Posted on: Monday, October 5, 2026 10:00:00 AM CST",
            "body_markdown": "The date will be announced later.",
        },
        {
            "title": "Quiz 1 Recap",
            "posted_on": "Posted on: Tuesday, October 20, 2026 10:00:00 AM CST",
            "body_markdown": "The quiz was held on October 13 and went well.",
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 10, 13))

    # 第一条是测验；第二条公告里「Assignment 1 deadline + 日期」现在也会收录。
    assert [(item.kind, item.title) for item in items] == [
        ("quiz", "In-Class Quiz-1 (Oct.13)"),
        ("assignment", "Assignment 1"),
    ]
    assert [item.due_date.isoformat() for item in items if item.due_date] == [
        "2026-10-13",
        "2026-10-11",
    ]
    assert items[0].course_code == "MDS5020"


def test_parse_announcement_due_items_drops_events_past_retention() -> None:
    """考完超过保留期的公告事件不再收录；最近几天内的仍保留，供回看。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")
    entries = [
        {
            "title": "In-Class Quiz-1 (Oct.13)",
            "posted_on": "Posted on: Tuesday, September 29, 2026 5:02:06 PM CST",
            "body_markdown": "In-Class Quiz-1 is scheduled for **Octorber 13, 2026**.",
        },
        {
            "title": "In-Class Quiz-0 (Oct.7)",
            "posted_on": "Posted on: Tuesday, September 22, 2026 5:02:06 PM CST",
            "body_markdown": "In-Class Quiz-0 is scheduled for **October 7, 2026**.",
        },
        {
            "title": "In-Class Quiz-Past (Oct.1)",
            "posted_on": "Posted on: Tuesday, September 15, 2026 5:02:06 PM CST",
            "body_markdown": "In-Class Quiz-Past is scheduled for **October 1, 2026**.",
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 10, 14))

    # 10/13 与 10/7（恰好 7 天）在保留期内，10/1 已超期。
    assert [item.title for item in items] == [
        "In-Class Quiz-1 (Oct.13)",
        "In-Class Quiz-0 (Oct.7)",
    ]


def test_parse_announcement_due_items_infers_year_across_term_boundary() -> None:
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")
    entries = [
        {
            "title": "Quiz 2 Details",
            "posted_on": "Posted on: Monday, December 7, 2026 10:00:00 AM CST",
            "body_markdown": "It will be held on January 10.",
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 12, 7))

    assert [item.due_date.isoformat() for item in items if item.due_date] == ["2027-01-10"]


def test_parse_announcement_due_items_recognizes_exams() -> None:
    """exam 系关键词与 midterm / final + test 组合算考试，日常措辞不算。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Final Exam Schedule",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "The final exam will be held on **December 15, 2026** in LT-1.",
        },
        {
            "title": "Midterm Test",
            "posted_on": "Posted on: Monday, October 5, 2026 10:00:00 AM CST",
            "body_markdown": "Midterm Test on November 3.",
        },
        {
            "title": "期末考试安排",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "考试时间为 2026年12月20日 9:00。",
        },
        {
            "title": "Mid-term Examination",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "The examination takes place on December 20, 2026.",
        },
        {
            "title": "Final project report",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "Submit the final report by December 1, 2026.",
        },
        {
            "title": "Lab 3 reminder",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "Please test your code on the sample data before Friday.",
        },
        {
            "title": "Week 6 slides",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "For example, the dataset posted on December 8, 2026 is optional.",
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 2))

    assert [(item.kind, item.title) for item in items] == [
        ("exam", "Final Exam Schedule"),
        ("exam", "Midterm Test"),
        ("exam", "期末考试安排"),
        ("exam", "Mid-term Examination"),
        ("assignment", "Final project report"),
    ]
    assert [item.due_date.isoformat() for item in items if item.due_date] == [
        "2026-12-15",
        "2026-11-03",
        "2026-12-20",
        "2026-12-20",
        "2026-12-01",
    ]


def test_parse_announcement_due_items_ignores_exam_mentioned_as_context() -> None:
    """考场调整公告里顺带提到 CET 考试，不该被当成一场考试待办。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18443_1", title="DDA5002:Optimization_L02")
    entries = [
        {
            "title": "Classroom Change on Dec 11",
            "posted_on": "Posted on: Tuesday, December 1, 2026 5:47:55 PM CST",
            "body_markdown": (
                "Dear students,\n\n"
                "Due to the university's preparations for the CET-4 and CET-6 exams, "
                "our DDA5002 class on Friday, December 11, will be moved from TB103 to TB102. "
                "The class time remains unchanged.\n\nBest,\n\nJ.Y"
            ),
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 12, 2))

    assert items == []


def test_parse_announcement_due_items_keeps_body_only_exam() -> None:
    """标题很泛但正文明确写考试日期时仍然收录，避免修过头。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Important notice",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "The final exam will be held on **December 15, 2026** in LT-1.",
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 2))

    assert [
        (item.kind, item.due_date.isoformat() if item.due_date else None) for item in items
    ] == [("exam", "2026-12-15")]


def test_parse_announcement_due_items_prefers_exam_over_quiz() -> None:
    """一条公告同时提到考试和测验时归为考试：覆盖测验内容的期末考不该被当成测验。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")
    entries = [
        {
            "title": "Final Exam and Quiz 4",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "The Final Exam covers Quiz 1-3 and is set for December 15, 2026.",
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 2))

    assert [
        (item.kind, item.due_date.isoformat() if item.due_date else None) for item in items
    ] == [("exam", "2026-12-15")]


def test_parse_announcement_due_items_reads_exam_date_on_next_line() -> None:
    """日期写在关键词的下一行（标题 + 空行 + Date: …）也要能读到，别被空行截断。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="DDA5002:Optimization_L02")
    entries = [
        {
            "title": "Midterm Exam Information",
            "posted_on": "Posted on: Saturday, October 24, 2026 2:48:55 PM CST",
            "body_markdown": (
                "Please note the following details for the upcoming midterm exam:\n\n"
                "**Date**: Sunday, November 1\n"
                "**Time**: 10:00 a.m.-12:00 p.m."
            ),
        },
        {
            "title": "Midterm Exam and Coding Assignment 2",
            "posted_on": "Posted on: Tuesday, October 27, 2026 2:36:47 PM CST",
            "body_markdown": (
                "Dear Students,\n\n"
                "1. Midterm Exam Schedule\n\n"
                "- Date: November 3, 2026, Tuesday\n"
                "- Time: 9:00-9:50 AM"
            ),
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 10, 31))

    assert [(item.kind, item.due_date.isoformat()) for item in items if item.due_date] == [
        ("exam", "2026-11-01"),
        ("exam", "2026-11-03"),
    ]


def test_parse_announcement_due_items_collects_assignment_deadlines() -> None:
    """公告里的作业截止行要能认出作业名：行内、上一行、公告标题三种写法。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Release of Homework 4&5",
            "posted_on": "Posted on: Saturday, October 24, 2026 5:25:09 PM CST",
            "body_markdown": (
                "Here are the deadlines:\n\n"
                "- **HW4:** Due by **Oct. 31 at 11:59 PM**.\n"
                "- **HW5:** Due by **Nov. 8 at 11:59 PM**."
            ),
        },
        {
            "title": "Assignment 3 Released",
            "posted_on": "Posted on: Saturday, October 17, 2026 11:20:22 PM CST",
            "body_markdown": (
                "Homework assignment 3 is now available on Blackboard. "
                "Please note that it is due by the end of the day on October 30th."
            ),
        },
        {
            "title": "Coding Assignment 2 Release",
            "posted_on": "Posted on: Tuesday, October 27, 2026 2:36:47 PM CST",
            "body_markdown": "2. Coding Assignment 2 Release\n\n- Deadline: 23:59, November 2, 2026",
        },
        {
            # 没有可识别的作业名：日期再新也不能当成作业 deadline
            "title": "Week 4 Materials Uploaded",
            "posted_on": "Posted on: Tuesday, September 29, 2026 9:02:16 AM CST",
            "body_markdown": "Reminder: the deadline is 11:59 pm, Oct. 29th.",
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 10, 31))

    assert [
        (item.kind, item.title, item.due_date.isoformat() if item.due_date else None)
        for item in items
    ] == [
        ("assignment", "HW4", "2026-10-31"),
        ("assignment", "HW5", "2026-11-08"),
        ("assignment", "Homework assignment 3", "2026-10-30"),
        ("assignment", "Assignment 2", "2026-11-02"),
    ]


def test_parse_announcement_due_items_accepts_unnumbered_homework() -> None:
    """主题式作业名（没有编号）也要收录：CSC5010 那道概率推理作业就是这种写法。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", code="CSC5010", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Homework on Probabilistic Reasoning",
            "posted_on": "Posted on: Wednesday, November 4, 2026 4:04:43 PM CST",
            "body_markdown": (
                "Homework on Probabilistic Reasoning is assigned.\n\nDeadline is Nov 15, 2026"
            ),
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 4))

    assert [
        (item.kind, item.title, item.due_date.isoformat() if item.due_date else None)
        for item in items
    ] == [("assignment", "Homework on Probabilistic Reasoning", "2026-11-15")]


def test_parse_announcement_due_items_reads_numbered_assignment_fixture() -> None:
    """DDA5002 的 Assignment 4 公告：编号式写法照旧能认出，日期取自 prose。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18443_1", code="DDA5002", title="DDA5002: Optimization")
    entries = [
        {
            "title": "Assignment 4 Released",
            "posted_on": "Posted on: Wednesday, November 4, 2026 1:42:39 PM CST",
            "body_markdown": (
                "Dear All,\n\n"
                "Homework assignment 4 is now available on Blackboard. Please note that it is "
                "due by the end of the day on November 13th.\n\n"
                "Best,\n\nJunchi Yang"
            ),
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 4))

    assert [
        (item.kind, item.title, item.due_date.isoformat() if item.due_date else None)
        for item in items
    ] == [("assignment", "Homework assignment 4", "2026-11-13")]


def test_parse_announcement_due_items_requires_deadline_wording() -> None:
    """标题里有 homework 也不够：截止行必须同时有日期和截止表达。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", code="CSC5010", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Homework 3 Released",
            "posted_on": "Posted on: Wednesday, November 4, 2026 4:04:43 PM CST",
            "body_markdown": (
                "Homework 3 solutions are posted.\n\nThe lecture on Nov 20 covers the exam."
            ),
        }
    ]

    assert parse_announcement_due_items(entries, course, today=date(2026, 11, 4)) == []


def test_parse_announcement_due_items_still_ignores_unrelated_deadline() -> None:
    """没有作业语境时，带截止词和日期的提醒仍然不收录（编号放宽不等于取消守卫）。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", code="CSC5010", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Week 4 Materials Uploaded",
            "posted_on": "Posted on: Tuesday, September 29, 2026 9:02:16 AM CST",
            "body_markdown": "Reminder: the deadline is 11:59 pm, Oct. 29th.",
        }
    ]

    assert parse_announcement_due_items(entries, course, today=date(2026, 10, 31)) == []
