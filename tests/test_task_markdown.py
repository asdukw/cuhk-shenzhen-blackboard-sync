"""待办清单中的排序、分组、勾选框、冲突说明与空列表。"""

from __future__ import annotations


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
