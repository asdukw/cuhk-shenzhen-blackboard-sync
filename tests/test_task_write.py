"""待办文件的增量写入、勾选保护、手写内容和旧格式迁移。"""

from __future__ import annotations

from pathlib import Path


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
