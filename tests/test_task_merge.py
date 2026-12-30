"""待办的跨来源合并、别名、冲突和结果字段。"""

from __future__ import annotations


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
