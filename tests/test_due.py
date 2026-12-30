"""课程待办（Due / To Do）、公告待办解析与 due.md 合并渲染的单元测试。"""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

# ---------------------------------------------------------------- Due / To Do


def test_parse_due_date_supports_blackboard_formats() -> None:
    from datetime import date

    from bb_sync.blackboard.scraper import parse_due_date

    assert parse_due_date(" - Due 10/21/26") == date(2026, 10, 21)
    assert parse_due_date("Due 1/2/2027") == date(2027, 1, 2)
    assert parse_due_date("No date") is None
    assert parse_due_date("Due 13/40/26") is None


def test_parse_due_entries_normalizes_and_deduplicates() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_due_entries

    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {"title": "  Homework   1  ", "due_text": " - Due 10/10/26 "},
        {"title": "Homework 1", "due_text": "- Due 10/10/2026"},
        {"title": "", "due_text": "Due 10/11/26"},
    ]

    items = parse_due_entries(entries, course)

    assert len(items) == 1
    assert items[0].title == "Homework 1"
    assert items[0].course_code == "CSC5010"
    assert items[0].due_date is not None
    assert items[0].due_date.isoformat() == "2026-10-10"


def test_scrape_due_items_extracts_only_leaf_rows() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import scrape_due_items
    from bb_sync.core.output import Console

    class FakePage:
        def goto(self, url: str, **kwargs):
            assert "id=_18482_1" in url
            return None

        def wait_for_selector(
            self, selector: str, timeout: int | None = None, state: str | None = None
        ) -> None:
            assert selector == "#pastDueView li, #dueView li"

        def wait_for_load_state(self, state: str | None = None, timeout: int | None = None) -> None:
            return None

        def wait_for_timeout(self, timeout: int) -> None:
            assert timeout <= 300

        def eval_on_selector_all(self, selector: str, script: str):
            assert selector == "#pastDueView li, #dueView li"
            assert "querySelector('.due')" in script
            return [{"title": "Homework 1", "due_text": "- Due 10/10/26"}]

    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")
    items = scrape_due_items(FakePage(), course, Console(quiet=True))  # type: ignore[arg-type]

    assert [item.title for item in items] == ["Homework 1"]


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
    ]
    assert [item.due_date.isoformat() for item in items if item.due_date] == [
        "2026-12-15",
        "2026-11-03",
        "2026-12-20",
        "2026-12-20",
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


def test_merge_due_items_prefers_todo_over_announcement_duplicate() -> None:
    """同一天、同一件事且叫法一致：保留 To Do 那份，不产生分歧标注。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    todo = DueItem("_1_1", "MDS5020", "DM", "Assignment 2", date(2026, 11, 2))
    duplicate = DueItem(
        "_1_1", "MDS5020", "DM", "Assignment 2", date(2026, 11, 2), kind="assignment"
    )
    exam = DueItem("_1_1", "MDS5020", "DM", "Midterm Exam", date(2026, 11, 2), kind="exam")

    merged = merge_due_items([todo], [duplicate, exam])

    # 同一天但不同的事（作业 vs 考试）都要保留
    assert merged == [todo, exam]


def test_merge_due_items_keeps_conflicting_announcement_title_as_alias() -> None:
    """To Do 与公告编号对不上时保留 To Do 的日期，但把公告叫法记成别名。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    todo = DueItem("_18443_1", "DDA5002", "DDA5002", "Assignment 5", date(2026, 11, 13))
    announcement = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA5002",
        "Homework assignment 4",
        date(2026, 11, 13),
        kind="assignment",
    )

    merged = merge_due_items([todo], [announcement])

    assert len(merged) == 1
    assert merged[0].title == "Assignment 5"
    assert merged[0].due_date == date(2026, 11, 13)
    assert merged[0].kind == "task"
    assert merged[0].aliases == ("Homework assignment 4",)


def test_merge_due_items_ignores_wording_only_difference() -> None:
    """同一编号的两种写法（HW4 与 Homework assignment 4）不算分歧。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    todo = DueItem("_1_1", "CSC5010", "AI", "HW4", date(2026, 10, 31))
    announcement = DueItem(
        "_1_1", "CSC5010", "AI", "Homework assignment 4", date(2026, 10, 31), kind="assignment"
    )

    merged = merge_due_items([todo], [announcement])

    assert merged == [todo]


def test_merge_due_items_keeps_unmatched_announcement_separate() -> None:
    """主题词不重叠时无法确认是同一件事：两条都留下，不做猜测性合并。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    todo = DueItem("_1_1", "CSC5010", "AI", "Assignment 5", date(2026, 11, 15))
    announcement = DueItem(
        "_1_1",
        "CSC5010",
        "AI",
        "Homework on Probabilistic Reasoning",
        date(2026, 11, 15),
        kind="assignment",
    )

    merged = merge_due_items([todo], [announcement])

    assert [item.title for item in merged] == [
        "Assignment 5",
        "Homework on Probabilistic Reasoning",
    ]


def test_merge_due_items_appends_announcement_without_todo() -> None:
    """To Do 模块没有对应条目时，公告推断的待办原样补进来，不带别名。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    announcement = DueItem(
        "_1_1",
        "CSC5010",
        "AI",
        "Homework on Probabilistic Reasoning",
        date(2026, 11, 15),
        kind="assignment",
    )

    merged = merge_due_items([], [announcement])

    assert merged == [announcement]
    assert merged[0].aliases == ()


def test_due_item_as_dict_includes_aliases() -> None:
    """--json 输出要带上别名，脚本能据此发现来源分歧。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem

    plain = DueItem("_1_1", "CSC5010", "AI", "HW4", date(2026, 10, 31))
    conflicted = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )

    assert plain.as_dict()["aliases"] == []
    assert conflicted.as_dict()["aliases"] == ["Homework assignment 4"]


def test_build_due_markdown_keeps_overdue_assignment_actionable() -> None:
    """公告推断的作业逾期仍算「已逾期」：它可能还没交，不能像考完的考试那样归档。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "HW4", date(2026, 10, 30), kind="assignment")

    markdown = build_due_markdown(
        [course],
        [item],
        generated_at=datetime(2026, 10, 31, 8, 30),
        today=date(2026, 10, 31),
    )

    assert "## 已逾期（1）" in markdown
    assert "（逾期 1 天）" in markdown
    assert "【作业】HW4" in markdown
    assert "已过期事件" not in markdown


def test_write_due_markdown_skips_unchanged_content(tmp_path: Path) -> None:
    """内容没变就不重写：否则每次运行都只多一行「更新时间」的 diff。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 31))

    first = write_due_markdown(
        path,
        [course],
        [item],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31, 9, 0),
    )
    before = path.read_text(encoding="utf-8")
    second = write_due_markdown(
        path,
        [course],
        [item],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31, 18, 0),
    )

    assert first is True
    assert second is False
    assert path.read_text(encoding="utf-8") == before
    assert "09:00" in before  # 保留原先的更新时间


def test_write_due_markdown_rewrites_when_content_changes(tmp_path: Path) -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    first_item = DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 31))
    second_item = DueItem("_1_1", "CSC5010", "AI", "Homework 2", date(2026, 11, 8))

    write_due_markdown(
        path, [course], [first_item], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31)
    )
    changed = write_due_markdown(
        path,
        [course],
        [first_item, second_item],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31),
    )

    assert changed is True
    assert "Homework 2" in path.read_text(encoding="utf-8")


def test_build_due_markdown_renders_checkboxes() -> None:
    """每条待办都是 GFM 任务列表项，写完可以直接勾选。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 31))

    markdown = build_due_markdown(
        [course], [item], generated_at=datetime(2026, 10, 31, 8, 30), today=date(2026, 10, 31)
    )

    assert "- [ ] **2026-10-31**" in markdown
    assert "`- [ ]` → `- [x]`" in markdown


def test_write_due_markdown_preserves_checked_items(tmp_path: Path) -> None:
    """在 due.md 里勾选后，下次同步保留 [x]；内容没变时连文件都不重写。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 31))

    write_due_markdown(
        path, [course], [item], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31, 9, 0)
    )
    # 模拟用户手动勾选
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] ", "- [x] ", 1), encoding="utf-8"
    )
    checked = path.read_text(encoding="utf-8")

    changed = write_due_markdown(
        path,
        [course],
        [item],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31, 18, 0),
    )

    assert changed is False
    assert path.read_text(encoding="utf-8") == checked
    assert "- [x] **2026-10-31**" in checked


def test_write_due_markdown_preserves_manual_sections(tmp_path: Path) -> None:
    """同步只改生成区；手写章节、备注和旧的完成记录都要原样保留。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    path.write_text(
        "# 课程待办\n\n"
        "## 现在优先做\n\n"
        "- [ ] **12/10 — CEC 期末论文**\n"
        "  - 先交电子版。\n\n"
        "## 已完成\n\n"
        "- [x] **2026-12-02 截止项** — CSC5010 Homework 5（已提前完成）。\n",
        encoding="utf-8",
    )
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", course.title, "Homework 5", date(2026, 12, 2))

    changed = write_due_markdown(
        path,
        [course],
        [item],
        today=date(2026, 12, 2),
        generated_at=datetime(2026, 12, 2, 21, 0),
    )

    text = path.read_text(encoding="utf-8")
    assert changed is True
    assert "## 现在优先做" in text
    assert "先交电子版。" in text
    assert "- [x] **2026-12-02 截止项** — CSC5010 Homework 5" in text
    # 手写的完成记录能认回本次待办，生成区不能又冒出一条未完成。
    assert "- [x] **2026-12-02**（今天）" in text
    assert text.count("CSC5010 Homework 5") == 1


def test_write_due_markdown_replaces_only_managed_block(tmp_path: Path) -> None:
    """第二次同步只替换标记之间的内容，标记之外新增的笔记不会丢。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    first = DueItem("_1_1", "CSC5010", course.title, "Homework 1", date(2026, 10, 31))
    second = DueItem("_1_1", "CSC5010", course.title, "Homework 2", date(2026, 11, 8))

    write_due_markdown(
        path, [course], [first], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31)
    )
    path.write_text(
        path.read_text(encoding="utf-8") + "\n## 我的笔记\n\n- 手动加一条。\n",
        encoding="utf-8",
    )

    write_due_markdown(
        path,
        [course],
        [first, second],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31, 20, 0),
    )

    text = path.read_text(encoding="utf-8")
    assert text.count("<!-- bb-sync:begin -->") == 1
    assert text.count("<!-- bb-sync:end -->") == 1
    assert "## 我的笔记" in text
    assert "手动加一条。" in text
    assert "Homework 2" in text


def test_write_due_markdown_migrates_legacy_file_without_duplicates(tmp_path: Path) -> None:
    """旧版没有标记的 due.md 迁移时，只保留手写内容，不复制旧的生成行。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    path.write_text(
        "# Blackboard 待办\n\n"
        "> 更新时间：2026-10-31 09:00（本地时间）\n"
        "> 已检查 1 门课程，发现 1 项待办；按优先级和截止日期排列。\n\n"
        "## 今天（1）\n\n"
        "- [ ] **2026-10-31**（今天） — "
        "[CSC5010](https://bb.cuhk.edu.cn/webapps/blackboard/execute/launcher"
        "?type=Course&id=_1_1) — Homework 1\n\n"
        "## 我的笔记\n\n"
        "- 这条要留着。\n",
        encoding="utf-8",
    )
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", course.title, "Homework 1", date(2026, 10, 31))

    write_due_markdown(
        path, [course], [item], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31)
    )

    text = path.read_text(encoding="utf-8")
    assert text.count("## 今天（1）") == 1
    assert "## 我的笔记" in text
    assert text.count("这条要留着。") == 1
    assert "# Blackboard 待办" in text


def test_write_due_markdown_keeps_check_when_relative_text_changes(tmp_path: Path) -> None:
    """跨天后「还有 N 天」变了，勾选仍然跟得住同一条待办。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "HW5", date(2026, 11, 8))

    write_due_markdown(
        path, [course], [item], today=date(2026, 11, 1), generated_at=datetime(2026, 11, 1, 9, 0)
    )
    assert "（还有 7 天）" in path.read_text(encoding="utf-8")
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] ", "- [x] ", 1), encoding="utf-8"
    )

    changed = write_due_markdown(
        path, [course], [item], today=date(2026, 11, 3), generated_at=datetime(2026, 11, 3, 9, 0)
    )

    text = path.read_text(encoding="utf-8")
    assert changed is True
    assert "- [x] **2026-11-08**（还有 5 天）" in text


def test_build_due_markdown_annotates_source_conflict() -> None:
    """来源叫法对不上时，标题后标注公告里的说法，并在头部说明括号含义。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    course = Course(bb_id="_18443_1", code="DDA5002", title="DDA5002: Optimization")
    item = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA5002",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )

    markdown = build_due_markdown(
        [course], [item], generated_at=datetime(2026, 11, 4, 21, 0), today=date(2026, 11, 4)
    )

    assert "Assignment 5（公告称 Homework assignment 4）" in markdown
    assert "括号里的「公告称 …」" in markdown


def test_build_due_markdown_omits_conflict_note_without_aliases() -> None:
    """没有分歧的日常清单不出现解释行，避免噪音。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "HW5", date(2026, 11, 8))

    markdown = build_due_markdown(
        [course], [item], generated_at=datetime(2026, 11, 4, 21, 0), today=date(2026, 11, 4)
    )

    assert "公告称" not in markdown
    assert "括号里的「公告称 …」" not in markdown


def test_write_due_markdown_keeps_check_when_alias_disappears(tmp_path: Path) -> None:
    """别名出现或消失不改变勾选签名：公告措辞变了，已完成状态仍要保住。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_18443_1", code="DDA5002", title="DDA5002: Optimization")
    base = DueItem("_18443_1", "DDA5002", "DDA5002", "Assignment 5", date(2026, 11, 13))
    conflicted = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA5002",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )

    write_due_markdown(
        path,
        [course],
        [conflicted],
        today=date(2026, 11, 4),
        generated_at=datetime(2026, 11, 4, 9, 0),
    )
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] ", "- [x] ", 1), encoding="utf-8"
    )

    changed = write_due_markdown(
        path, [course], [base], today=date(2026, 11, 4), generated_at=datetime(2026, 11, 4, 18, 0)
    )

    text = path.read_text(encoding="utf-8")
    assert changed is True
    assert "- [x] **2026-11-13**" in text
    assert "公告称" not in text


def test_conflict_note_reports_count() -> None:
    """运行汇总里要有一句分歧数量提示；没有分歧时返回 None。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import conflict_note

    plain = DueItem("_1_1", "CSC5010", "AI", "HW5", date(2026, 11, 8))
    conflicted = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )

    assert conflict_note([plain]) is None
    assert conflict_note([plain, conflicted]) == "发现 1 处来源分歧（已在 due.md 括号中标注）"


def test_due_stats_as_dict_exposes_aliases() -> None:
    """``bb-sync due --json`` 的条目里要带别名，脚本可据此发现分歧。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem, DueStats

    item = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )
    stats = DueStats(path="due.md", items=[item], courses=["DDA5002"])

    payload = stats.as_dict()
    items = payload["items"]

    assert isinstance(items, list)
    assert items[0]["aliases"] == ["Homework assignment 4"]


def test_scrape_and_write_announcements_from_global_page(tmp_path: Path) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import scrape_announcement_entries, write_announcements
    from bb_sync.core.output import Console

    class FakePage:
        def goto(self, url: str, **kwargs):
            assert "viewChoice=3" in url
            assert "course_id=" not in url
            return None

        def wait_for_selector(
            self, selector: str, timeout: int | None = None, state: str | None = None
        ) -> None:
            assert selector == "#announcementList > li"

        def wait_for_load_state(self, state: str | None = None, timeout: int | None = None) -> None:
            return None

        def wait_for_timeout(self, timeout: int) -> None:
            assert timeout <= 300

        def eval_on_selector_all(self, selector: str, script: str):
            assert selector == "#announcementList > li"
            assert "h3.item" in script
            assert ".vtbegenerated" in script
            assert "body_markdown" in script
            assert "toMarkdown" in script
            assert "posted_to" in script
            return [
                {
                    "title": "DDA5002 Tutorial 1 Recording",
                    "posted_on": "Posted on: Tuesday, September 15, 2026",
                    "body_markdown": (
                        "The recording is now available.\\n\\n"
                        "[Recording](https://example.com/recording)\\n\\n"
                        "![公告图片](https://example.com/qr.png)"
                    ),
                    "posted_by": "Posted by: Zhiqi\nPosted to: DDA5002:Optimization_L02",
                    "posted_to": "DDA5002:Optimization_L02",
                },
                {
                    "title": "Assignment 1 Released",
                    "posted_on": "Posted on: Monday, September 14, 2026",
                    "body_markdown": "Homework assignment 1 is now available.",
                    "posted_by": "Posted by: Junchi\nPosted to: DDA5002:Optimization_L02",
                    "posted_to": "DDA5002:Optimization_L02",
                },
            ]

    entries = scrape_announcement_entries(FakePage())  # type: ignore[arg-type]
    assert entries[0]["posted_to"] == "DDA5002:Optimization_L02"

    course = Course(bb_id="_18443_1", title="DDA5002:Optimization_L02")
    course_dir = tmp_path / "DDA5002_Optimization"
    count = write_announcements(
        course,
        course_dir,
        entries,
        False,
        Console(quiet=True),
    )

    markdown = (course_dir / "announcements.md").read_text(encoding="utf-8")
    assert count == 2
    assert "## DDA5002 Tutorial 1 Recording" in markdown
    assert "## Assignment 1 Released" in markdown
    assert "The recording is now available." in markdown
    assert "Homework assignment 1 is now available." in markdown
    assert "[Recording](https://example.com/recording)" in markdown
    assert "![公告图片](https://example.com/qr.png)" in markdown
    assert markdown.count("Posted by:") == 2
    assert "(无标题)" not in markdown


def test_group_announcement_entries_distributes_by_title_and_code() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import group_announcement_entries

    cross_listed = Course(
        bb_id="_18600_1", title="MDS5122:Deep Learning and Their Applications_L01"
    )
    dda = Course(bb_id="_18443_1", title="DDA5002:Optimization_L02")
    csc = Course(bb_id="_18482_1", title="CSC5010:Artificial Intelligence_L01 (2026-27 Term 1)")
    cec = Course(bb_id="_18514_1", title="CEC5010:Dialectics of Nature_L01L02L03")
    entries = [
        {
            "title": "DL",
            "posted_to": (
                "AIR5011/MDS5122:Deep Learning/Deep Learning and Their Applications "
                "(AY2026-27 Term1)"
            ),
        },
        {"title": "DDA", "posted_to": "DDA5002:Optimization_L02"},
        {"title": "CSC", "posted_to": "CSC5010:Artificial Intelligence_L01  (2026-27 Term 1)"},
        {
            "title": "DDA legacy",
            "posted_by": "Posted by: X\nPosted to: DDA5002:Optimization_L02",
        },
        {"title": "Institution", "posted_to": "Institution"},
    ]

    groups = group_announcement_entries(entries, [cross_listed, dda, csc, cec])

    assert [entry["title"] for entry in groups[cross_listed.bb_id]] == ["DL"]
    assert [entry["title"] for entry in groups[dda.bb_id]] == ["DDA", "DDA legacy"]
    assert [entry["title"] for entry in groups[csc.bb_id]] == ["CSC"]
    assert groups[cec.bb_id] == []


def test_group_announcement_entries_drops_ambiguous_course_code() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import group_announcement_entries

    section_a = Course(bb_id="_1_1", title="CSC5010:Artificial Intelligence_L01")
    section_b = Course(bb_id="_2_1", title="CSC5010:Artificial Intelligence_L02")
    entries = [{"title": "Ambiguous", "posted_to": "CSC5010:Artificial Intelligence"}]

    groups = group_announcement_entries(entries, [section_a, section_b])

    assert groups == {section_a.bb_id: [], section_b.bb_id: []}


def test_build_due_markdown_prioritizes_and_sorts() -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    courses = [
        Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence"),
        Course(bb_id="_2_1", title="MDS5122: Deep Learning"),
    ]
    items = [
        DueItem(
            "_2_1", "MDS5122", courses[1].title, "Assignment_1", date(2026, 10, 21), "Due 10/21/26"
        ),
        DueItem(
            "_1_1", "CSC5010", courses[0].title, "Homework 2", date(2026, 10, 10), "Due 10/10/26"
        ),
        DueItem(
            "_1_1", "CSC5010", courses[0].title, "Homework 1", date(2026, 10, 10), "Due 10/10/26"
        ),
        DueItem("_1_1", "CSC5010", courses[0].title, "Overdue", date(2026, 9, 27), "Due 09/27/26"),
        DueItem(
            "_1_1", "CSC5010", courses[0].title, "Today task", date(2026, 9, 28), "Due 09/28/26"
        ),
        DueItem("_1_1", "CSC5010", courses[0].title, "Unknown", None, ""),
    ]

    markdown = build_due_markdown(
        courses,
        items,
        generated_at=datetime(2026, 9, 28, 8, 30),
        today=date(2026, 9, 28),
    )

    assert markdown.index("## 已逾期（1）") < markdown.index("## 今天（1）")
    assert markdown.index("## 今天（1）") < markdown.index("## 之后（3）")
    assert markdown.index("## 之后（3）") < markdown.index("## 日期未知（1）")
    assert "**2026-09-27**（逾期 1 天）" in markdown
    assert "**2026-09-28**（今天）" in markdown
    assert markdown.index("Homework 1") < markdown.index("Homework 2")
    assert "Assignment\\_1" in markdown
    assert "[CSC5010](https://bb.cuhk.edu.cn/webapps/blackboard/execute/launcher" in markdown


def test_build_due_markdown_marks_announcement_quiz_and_exam() -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    courses = [Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")]
    items = [
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "In-Class Quiz-1 (Oct.13)",
            date(2026, 10, 13),
            kind="quiz",
        ),
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "Final Exam",
            date(2026, 12, 15),
            kind="exam",
        ),
    ]

    markdown = build_due_markdown(
        courses,
        items,
        generated_at=datetime(2026, 10, 2, 8, 30),
        today=date(2026, 10, 2),
    )

    assert "其中公告里的测验 1 项、考试 1 项已一并作为待办列出。" in markdown
    assert "【测验】In-Class Quiz-1 (Oct.13)" in markdown
    assert "【考试】Final Exam" in markdown


def test_build_due_markdown_separates_past_events() -> None:
    """考完的公告事件单独成区：既不占「已逾期」，也不计进待办汇总。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    courses = [Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")]
    items = [
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "In-Class Quiz-1 (Oct.13)",
            date(2026, 10, 13),
            kind="quiz",
        ),
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "Assignment 1",
            date(2026, 10, 10),
            "Due 10/10/26",
        ),
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "Midterm Exam",
            date(2026, 11, 17),
            kind="exam",
        ),
    ]

    markdown = build_due_markdown(
        courses,
        items,
        generated_at=datetime(2026, 10, 14, 21, 30),
        today=date(2026, 10, 14),
    )

    assert "## 已逾期（1）" in markdown
    assert "**2026-10-10**（逾期 4 天）" in markdown
    assert "## 已过期事件（1）" in markdown
    assert "**2026-10-13**（已过 1 天）" in markdown
    # 过期事件排在待办分组之后，不挤占优先级
    assert markdown.index("## 之后（1）") < markdown.index("## 已过期事件（1）")
    # 汇总只把还能行动的考试算进待办
    assert "其中公告里的考试 1 项已一并作为待办列出。" in markdown
    assert "另有 1 项公告里的测验/考试日期已过，列在最后仅供回看。" in markdown


def test_due_item_as_dict_includes_kind() -> None:
    from datetime import date

    from bb_sync.blackboard.models import DueItem

    item = DueItem(
        "_1_1",
        "MDS5020",
        "MDS5020:Data Mining_L01",
        "In-Class Quiz-1",
        date(2026, 10, 13),
        kind="quiz",
    )

    assert item.as_dict()["kind"] == "quiz"

    exam = DueItem(
        "_1_1",
        "MDS5020",
        "MDS5020:Data Mining_L01",
        "Final Exam",
        date(2026, 12, 15),
        kind="exam",
    )

    assert exam.as_dict()["kind"] == "exam"


def test_build_due_markdown_empty_writes_congratulations() -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course
    from bb_sync.core.due import build_due_markdown

    markdown = build_due_markdown(
        [Course(bb_id="_1_1", title="CSC5010")],
        [],
        generated_at=datetime(2026, 9, 28, 8, 30),
        today=date(2026, 9, 28),
    )

    assert "## Congratulations! 🎉" in markdown
    assert "当前没有待办事项" in markdown


def test_build_due_markdown_partial_failure_does_not_congratulate() -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course
    from bb_sync.core.due import build_due_markdown

    markdown = build_due_markdown(
        [Course(bb_id="_1_1", title="CSC5010")],
        [],
        failed=1,
        generated_at=datetime(2026, 9, 28, 8, 30),
        today=date(2026, 9, 28),
    )

    assert "Congratulations" not in markdown
    assert "结果可能不完整" in markdown
    assert "1 门课程抓取失败" in markdown


@pytest.mark.parametrize("dry_run", [False, True])
def test_run_sync_integrates_due_markdown(monkeypatch, tmp_path: Path, dry_run: bool) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    class DummyPage:
        request = None

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    monkeypatch.setattr(
        service.launcher,
        "open_page",
        lambda *args, **kwargs: contextlib.nullcontext(DummyPage()),
    )
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "sync_course", lambda *args, **kwargs: None)
    monkeypatch.setattr(service.scraper, "scrape_courses", lambda page, include, console: [course])
    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda page, course, console: [])
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", lambda page: [])

    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=False),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
        dry_run=dry_run,
    )
    service.run_sync(options)

    due_file = tmp_path / "due.md"
    assert due_file.exists() is (not dry_run)
    if not dry_run:
        assert "## Congratulations! 🎉" in due_file.read_text(encoding="utf-8")


def test_run_sync_fetches_announcements_once_and_distributes(monkeypatch, tmp_path: Path) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    class DummyPage:
        request = None

    course_a = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course_b = Course(bb_id="_2_1", title="DDA5002:Optimization_L02")
    fetch_calls: list[object] = []

    def fake_entries(page):
        fetch_calls.append(page)
        return [
            {"title": "A", "posted_to": "CSC5010: Artificial Intelligence"},
            {"title": "B", "posted_to": "DDA5002:Optimization_L02"},
        ]

    seen: dict[str, list[str]] = {}

    def fake_sync_course(page, course, course_dir, options, stats, downloads, announcements=None):
        seen[course.bb_id] = [entry["title"] for entry in announcements or []]

    monkeypatch.setattr(
        service.launcher,
        "open_page",
        lambda *args, **kwargs: contextlib.nullcontext(DummyPage()),
    )
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "sync_course", fake_sync_course)
    monkeypatch.setattr(
        service.scraper, "scrape_courses", lambda page, include, console: [course_a, course_b]
    )
    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda page, course, console: [])
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", fake_entries)

    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=True),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
    )
    service.run_sync(options)

    assert len(fetch_calls) == 1
    assert seen == {course_a.bb_id: ["A"], course_b.bb_id: ["B"]}


def test_scan_due_items_merges_quiz_and_tracks_failures(monkeypatch) -> None:
    from datetime import date

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core import service
    from bb_sync.core.output import Console

    course_a = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course_b = Course(bb_id="_2_1", title="MDS5020:Data Mining_L01")
    course_c = Course(bb_id="_3_1", title="DDA5002:Optimization_L02")
    homework = DueItem("_1_1", "CSC5010", course_a.title, "Homework 1", date(2026, 10, 10))
    quiz = DueItem(
        "_2_1",
        "MDS5020",
        course_b.title,
        "In-Class Quiz-1 (Oct.13)",
        date(2026, 10, 13),
        kind="quiz",
    )

    def fake_due(page, course, console):
        if course is not course_a:
            raise RuntimeError("主页超时")
        return [homework]

    def fake_parse(entries, course):
        if course is course_c:
            raise RuntimeError("公告解析失败")
        return [quiz] if course is course_b else []

    announcements = {
        course_a.bb_id: [],
        course_b.bb_id: [{"quiz": "entry"}],
        course_c.bb_id: [],
    }
    monkeypatch.setattr(service.scraper, "scrape_due_items", fake_due)
    monkeypatch.setattr(service.scraper, "parse_announcement_due_items", fake_parse)

    scan = service._scan_due_items(
        None, [course_a, course_b, course_c], Console(quiet=True), announcements
    )

    assert [item.title for item in scan.items] == ["Homework 1", "In-Class Quiz-1 (Oct.13)"]
    assert scan.todo_failed == 2
    assert scan.announcement_failed == 1
    assert scan.both_failed == 1
    assert scan.incomplete == 2


def test_scan_due_items_global_announcement_failure_marks_all_courses(monkeypatch) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    courses = [
        Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence"),
        Course(bb_id="_2_1", title="MDS5020:Data Mining_L01"),
    ]
    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda page, course, console: [])

    scan = service._scan_due_items(None, courses, Console(quiet=True), None)

    assert scan.todo_failed == 0
    assert scan.announcement_failed == len(courses)
    assert scan.both_failed == 0
    assert scan.incomplete == len(courses)


def test_load_announcements_groups_entries_once(monkeypatch) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    calls: list[object] = []

    def fake_entries(page):
        calls.append(page)
        return [{"title": "A", "posted_to": "CSC5010: Artificial Intelligence"}]

    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", fake_entries)
    course_a = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course_b = Course(bb_id="_2_1", title="MDS5020:Data Mining_L01")

    groups = service._load_announcements(object(), [course_a, course_b], Console(quiet=True))

    assert len(calls) == 1
    assert groups is not None
    assert [entry["title"] for entry in groups[course_a.bb_id]] == ["A"]
    assert groups[course_b.bb_id] == []


def test_load_announcements_failure_returns_none(monkeypatch) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    def fake_entries(page):
        raise RuntimeError("公告超时")

    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", fake_entries)
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")

    assert service._load_announcements(None, [course], Console(quiet=True)) is None


class _RecordingConsole:
    """记录诊断输出的假 Console：``line`` 的片段按文本拼回整行。"""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.rules: list[str] = []

    def log(self, message: str = "", **kwargs: object) -> None:
        self.messages.append(message)

    def line(self, *segments: tuple[str, str]) -> None:
        self.messages.append("".join(chunk for chunk, _style in segments))

    def rule(self, title: str = "") -> None:
        self.rules.append(title)


def test_print_due_details_one_item_per_line() -> None:
    from datetime import date
    from typing import cast

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core import service
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    service._print_due_details(
        console,
        [
            DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 10)),
            DueItem("_2_1", "MDS5122", "DL", "Reading", None),
            DueItem("_3_1", "MDS5020", "DM", "Quiz 1", date(2026, 10, 13), kind="quiz"),
            DueItem("_4_1", "CSC5010", "AI", "Final Exam", date(2026, 12, 15), kind="exam"),
            DueItem(
                "_5_1",
                "DDA5002",
                "DDA",
                "Assignment 5",
                date(2026, 11, 13),
                aliases=("Homework assignment 4",),
            ),
        ],
        today=date(2026, 10, 14),
    )

    # 只有已经过去的条目带状态：逾期的是「还没交」，考完的是「已经考过」。
    # 明细行也要带上来源分歧，终端里就能看出教务的编号与公告对不上。
    assert fake.rules == ["待办明细"]
    assert fake.messages == [
        "[due] 2026-10-10（逾期 4 天） | CSC5010 | Homework 1",
        "[due] 日期未知 | MDS5122 | Reading",
        "[due] 2026-10-13（已过 1 天） | MDS5020 | 【测验】Quiz 1",
        "[due] 2026-12-15 | CSC5010 | 【考试】Final Exam",
        "[due] 2026-11-13 | DDA5002 | Assignment 5（公告称 Homework assignment 4）",
    ]


def test_display_title_joins_multiple_aliases() -> None:
    """同一件事有多个公告叫法时用顿号连起来，与 due.md 渲染保持一致。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import display_title

    plain = DueItem("_1_1", "CSC5010", "AI", "HW5", date(2026, 11, 8))
    conflicted = DueItem(
        "_1_1",
        "DDA5002",
        "DDA",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4", "HW4"),
    )

    assert display_title(plain) == "HW5"
    assert display_title(conflicted) == "Assignment 5（公告称 Homework assignment 4、HW4）"


def test_sync_course_records_new_files_with_course_and_category(
    monkeypatch, tmp_path: Path
) -> None:
    """新落盘的文件要连同课程、类别、相对路径一起记入明细。"""
    from bb_sync.blackboard.models import Course, FileItem, SyncStats
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course.slug = "CSC5010_AI"
    item = FileItem(name="Homework 1", url="https://bb/bbcswebdav/hw1", category="assignments")

    monkeypatch.setattr(
        service.scraper, "collect_menu_links", lambda page, course: [("https://bb/area", "内容")]
    )
    monkeypatch.setattr(service.scraper, "find_files", lambda *args, **kwargs: [item])

    class FakeDownloads:
        def download_item(self, item, course_dir, dry_run, index):
            return ("downloaded", "Homework 1.pdf")

    stats = SyncStats()
    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=False),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
    )
    course_dir = tmp_path / "CSC5010_AI"
    service.sync_course(None, course, course_dir, options, stats, FakeDownloads())  # type: ignore[arg-type]

    assert stats.downloaded == 1
    saved = stats.files[0]
    assert saved.course == "CSC5010"
    assert saved.category == "assignments"
    # 作业按 hwN 归档，明细里给的是相对课程目录的路径
    assert saved.name == "assignments/hw1/Homework 1.pdf"
    assert Path(saved.path) == course_dir / "assignments" / "hw1" / "Homework 1.pdf"


def test_sync_course_prefers_specific_category_for_duplicate_names(
    monkeypatch, tmp_path: Path
) -> None:
    """同名文件同时挂在 lectures 与 assignments 内容区时先处理 assignments。"""
    from bb_sync.blackboard.models import Course, FileItem, SyncStats
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    lecture = FileItem(name="Project.zip", url="https://bb/lectures/project", category="lectures")
    assignment = FileItem(
        name="Project.zip", url="https://bb/assignments/project", category="assignments"
    )
    seen: list[tuple[str, str]] = []

    class FakeDownloads:
        def download_item(self, item, course_dir, dry_run, index):
            seen.append((item.category, item.url))
            return ("downloaded", "Project.zip")

    monkeypatch.setattr(
        service.scraper, "collect_menu_links", lambda page, course: [("https://bb/area", "内容")]
    )
    monkeypatch.setattr(
        service.scraper, "find_files", lambda *args, **kwargs: [lecture, assignment]
    )
    service.sync_course(
        None,
        course,
        tmp_path / "CSC5010_AI",
        service.SyncOptions(
            settings=Settings(root=str(tmp_path), announcements=False),
            config_path=tmp_path / "config.yaml",
            root=tmp_path,
            console=Console(quiet=True),
        ),
        SyncStats(),
        FakeDownloads(),  # type: ignore[arg-type]
    )

    assert seen == [("assignments", assignment.url), ("lectures", lecture.url)]


def test_saved_files_are_not_recorded_when_skipped(monkeypatch, tmp_path: Path) -> None:
    """已存在 / dry-run 的文件不算「新下载」，不进明细。"""
    from bb_sync.blackboard.models import Course, FileItem, SyncStats
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = FileItem(name="Lec 1.pdf", url="https://bb/bbcswebdav/lec1", category="lectures")
    monkeypatch.setattr(
        service.scraper, "collect_menu_links", lambda page, course: [("https://bb/area", "内容")]
    )
    monkeypatch.setattr(service.scraper, "find_files", lambda *args, **kwargs: [item])

    class FakeDownloads:
        def download_item(self, item, course_dir, dry_run, index):
            return ("exists", "lectures/Lec 1.pdf")

    stats = SyncStats()
    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=False),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
    )
    service.sync_course(None, course, tmp_path / "c", options, stats, FakeDownloads())  # type: ignore[arg-type]

    assert stats.exists == 1
    assert stats.files == []


def test_print_saved_files_one_item_per_line() -> None:
    from typing import cast

    from bb_sync.blackboard.models import SavedFile
    from bb_sync.core import service
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    service._print_saved_files(
        console,
        [
            SavedFile(
                "CSC5010", "lectures", "lectures/Lec 5.pdf", "C:/courses/CSC5010/lectures/Lec 5.pdf"
            ),
            SavedFile(
                "MDS5020",
                "assignments",
                "assignments/hw2/report.pdf",
                "C:/courses/MDS5020/assignments/hw2/report.pdf",
            ),
        ],
    )

    assert fake.rules == ["新下载明细"]
    assert fake.messages == [
        "[new] CSC5010 | lectures/Lec 5.pdf",
        "[new] MDS5020 | assignments/hw2/report.pdf",
    ]


def test_print_saved_files_skips_empty_section() -> None:
    from typing import cast

    from bb_sync.core import service
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    service._print_saved_files(console, [])

    # 没有新文件时不打标题，避免空区块
    assert fake.rules == []
    assert fake.messages == []


def test_sync_stats_as_dict_carries_new_files() -> None:
    from bb_sync.blackboard.models import SavedFile, SyncStats

    stats = SyncStats(downloaded=1)
    stats.files.append(
        SavedFile(
            "CSC5010", "lectures", "lectures/Lec 1.pdf", "C:/courses/CSC5010/lectures/Lec 1.pdf"
        )
    )

    payload = stats.as_dict()

    assert payload["downloaded"] == 1
    assert payload["files"] == [
        {
            "course": "CSC5010",
            "category": "lectures",
            "name": "lectures/Lec 1.pdf",
            "path": "C:/courses/CSC5010/lectures/Lec 1.pdf",
        }
    ]


def test_console_line_writes_to_stderr_without_ansi_when_not_tty(capsys) -> None:
    """带样式的诊断行只走 stderr；非 TTY（测试 / 管道）下不发转义序列。"""
    from bb_sync.core.output import Console

    Console().line(("课程 ", ""), ("CSC5010", "cyan"))
    out, err = capsys.readouterr()
    assert out == ""
    assert "课程 CSC5010" in err
    assert "" not in err

    Console(quiet=True).line(("课程 ", ""), ("CSC5010", "cyan"))
    out, err = capsys.readouterr()
    assert (out, err) == ("", "")


def test_print_due_details_empty_writes_congratulations() -> None:
    from typing import cast

    from bb_sync.core import service
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    service._print_due_details(console, [])

    # 没有待办时不打印空的明细标题
    assert fake.rules == []
    assert fake.messages == ["[due] Congratulations! 没有待办。"]


# ---------------------------------------------------------------- due.md 防覆盖保护


def test_update_due_markdown_skips_overwrite_when_scope_narrowed(tmp_path: Path) -> None:
    """缩小课程范围（如 --course 单课）时必须保留原 due.md 中的其他课程、勾选与手写备忘。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import DueWriteStatus, update_due_markdown

    path = tmp_path / "due.md"
    c1 = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    c2 = Course(bb_id="_2_1", title="MDS5110: NLP")
    i1 = DueItem("_1_1", "CSC5010", c1.title, "Homework 1", date(2026, 11, 10))
    i2 = DueItem("_2_1", "MDS5110", c2.title, "Project Proposal", date(2026, 11, 15))

    status = update_due_markdown(
        path,
        [c1, c2],
        [i1, i2],
        today=date(2026, 11, 1),
        generated_at=datetime(2026, 11, 1, 9, 0),
    )
    assert status == DueWriteStatus.WRITTEN

    # 手工勾选两项并在标记区前后添加备忘
    original = (
        "# 顶部手写备忘\n\n"
        + path.read_text(encoding="utf-8").replace("- [ ] ", "- [x] ")
        + "\n## 底部手写计划\n\n- 周末复习。\n"
    )
    path.write_text(original, encoding="utf-8")

    # 1. 同范围重复同步：顶部/底部备忘与两处勾选均完整保留
    same = update_due_markdown(
        path,
        [c1, c2],
        [i1, i2],
        today=date(2026, 11, 1),
        generated_at=datetime(2026, 11, 1, 10, 0),
    )
    assert same in (DueWriteStatus.WRITTEN, DueWriteStatus.UNCHANGED)
    after_same = path.read_text(encoding="utf-8")
    assert "# 顶部手写备忘" in after_same
    assert "## 底部手写计划" in after_same
    assert after_same.count("- [x] ") == 2

    # 2. 仅同步 c1 单课：触发范围保护，文件字节级不变
    before_narrow = path.read_bytes()
    narrow = update_due_markdown(
        path,
        [c1],
        [i1],
        today=date(2026, 11, 1),
        generated_at=datetime(2026, 11, 1, 11, 0),
    )
    assert narrow == DueWriteStatus.SKIPPED_SCOPE
    assert path.read_bytes() == before_narrow


def test_update_due_markdown_allows_update_when_missing_course_is_retired(tmp_path: Path) -> None:
    """原清单里的课程被用户显式退役后，全量同步应正常更新 due.md。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import DueWriteStatus, update_due_markdown

    path = tmp_path / "due.md"
    c1 = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    c2 = Course(bb_id="_2_1", title="MDS5110: NLP")
    i1 = DueItem("_1_1", "CSC5010", c1.title, "Homework 1", date(2026, 11, 10))
    i2 = DueItem("_2_1", "MDS5110", c2.title, "Project Proposal", date(2026, 11, 15))

    assert (
        update_due_markdown(
            path, [c1, c2], [i1, i2], today=date(2026, 11, 1), generated_at=datetime(2026, 11, 1)
        )
        == DueWriteStatus.WRITTEN
    )

    status = update_due_markdown(
        path,
        [c1],
        [i1],
        retired_course_ids={"_2_1"},
        today=date(2026, 11, 1),
        generated_at=datetime(2026, 11, 2),
    )
    assert status == DueWriteStatus.WRITTEN
    text = path.read_text(encoding="utf-8")
    assert "Homework 1" in text
    assert "Project Proposal" not in text


def test_update_due_markdown_protects_legacy_file_on_narrow_scope(tmp_path: Path) -> None:
    """没有 bb-sync:courses 标记的旧版 due.md 也能识别课程范围缩小并拒绝覆盖。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import DueWriteStatus, update_due_markdown

    path = tmp_path / "due.md"
    legacy = (
        "# Blackboard 待办\n\n"
        "> 更新时间：2026-10-31 09:00（本地时间）\n"
        "> 已检查 2 门课程，发现 2 项待办；按优先级和截止日期排列。\n\n"
        "## 未来 7 天（2）\n\n"
        "- [x] **2026-11-05**（还有 5 天） — "
        "[CSC5010](https://bb.cuhk.edu.cn/webapps/blackboard/execute/launcher"
        "?type=Course&id=_1_1) — Homework 1\n"
        "- [ ] **2026-11-06**（还有 6 天） — "
        "[MDS5110](https://bb.cuhk.edu.cn/webapps/blackboard/execute/launcher"
        "?type=Course&id=_2_1) — Lab 2\n"
    )
    path.write_text(legacy, encoding="utf-8")
    c1 = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    i1 = DueItem("_1_1", "CSC5010", c1.title, "Homework 1", date(2026, 11, 5))

    status = update_due_markdown(
        path, [c1], [i1], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31, 12, 0)
    )
    assert status == DueWriteStatus.SKIPPED_SCOPE
    assert path.read_text(encoding="utf-8") == legacy


def test_update_due_markdown_skips_overwrite_on_partial_read_failure(tmp_path: Path) -> None:
    """扫描存在真实的页面/网络读取失败（failed > 0）时，不覆盖已有 due.md。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import DueWriteStatus, update_due_markdown

    path = tmp_path / "due.md"
    c1 = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    c2 = Course(bb_id="_2_1", title="MDS5110: NLP")
    i1 = DueItem("_1_1", "CSC5010", c1.title, "Homework 1", date(2026, 11, 10))
    i2 = DueItem("_2_1", "MDS5110", c2.title, "Project Proposal", date(2026, 11, 15))

    assert (
        update_due_markdown(
            path, [c1, c2], [i1, i2], today=date(2026, 11, 1), generated_at=datetime(2026, 11, 1)
        )
        == DueWriteStatus.WRITTEN
    )
    before = path.read_bytes()

    status = update_due_markdown(
        path,
        [c1, c2],
        [i1],
        failed=1,
        today=date(2026, 11, 1),
        generated_at=datetime(2026, 11, 1, 12, 0),
    )
    assert status == DueWriteStatus.SKIPPED_INCOMPLETE
    assert path.read_bytes() == before


def test_run_sync_and_run_due_keep_existing_due_on_partial_failure_or_narrow_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """service 层在部分课程读取失败或单课范围缩小时均保护现有 due.md。"""
    from datetime import date

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    class DummyPage:
        request = None

    c1 = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    c2 = Course(bb_id="_2_1", title="MDS5110: NLP")
    i1 = DueItem("_1_1", "CSC5010", c1.title, "Homework 1", date(2026, 11, 10))
    i2 = DueItem("_2_1", "MDS5110", c2.title, "Lab 1", date(2026, 11, 12))

    monkeypatch.setattr(
        service.launcher,
        "open_page",
        lambda *args, **kwargs: contextlib.nullcontext(DummyPage()),
    )
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "sync_course", lambda *args, **kwargs: None)
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", lambda page: [])

    def fake_courses(page, include, console):
        if include == ["CSC5010"]:
            return [c1]
        return [c1, c2]

    monkeypatch.setattr(service.scraper, "scrape_courses", fake_courses)
    monkeypatch.setattr(
        service.scraper,
        "scrape_due_items",
        lambda page, course, console: [i1] if course.bb_id == "_1_1" else [i2],
    )

    # 先全量生成 due.md
    service.run_due(
        service.DueOptions(
            settings=Settings(root=str(tmp_path)),
            root=tmp_path,
            console=Console(quiet=True),
        )
    )
    due_path = tmp_path / "due.md"
    baseline = due_path.read_bytes()
    assert b"Homework 1" in baseline and b"Lab 1" in baseline

    # 单课 run --course CSC5010 不覆盖 due.md
    service.run_sync(
        service.SyncOptions(
            settings=Settings(root=str(tmp_path), announcements=False),
            config_path=tmp_path / "config.yaml",
            root=tmp_path,
            console=Console(quiet=True),
            courses=["CSC5010"],
        )
    )
    assert due_path.read_bytes() == baseline

    # 模拟 1 门课 To Do 网络异常：run_due 仍保留原 due.md
    def flaky_due(page, course, console):
        if course.bb_id == "_2_1":
            raise RuntimeError("network timeout")
        return [i1]

    monkeypatch.setattr(service.scraper, "scrape_due_items", flaky_due)
    service.run_due(
        service.DueOptions(
            settings=Settings(root=str(tmp_path)),
            root=tmp_path,
            console=Console(quiet=True),
        )
    )
    assert due_path.read_bytes() == baseline
