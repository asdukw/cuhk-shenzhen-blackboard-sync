"""验证扫描范围、历史清单保护、勾选归属和连续同步。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.deadlines import read_grade_deadlines
from bb_sync.blackboard.models import (
    ContentEntry,
    ContentScan,
    Course,
    DeadlineEvidence,
    DueFileStatus,
    DueItem,
)
from bb_sync.core import due, service
from bb_sync.core.deadline_time import MISSING_DATE, resolve_deadline
from bb_sync.core.due import (
    build_due_markdown,
    merge_due_items,
    merge_grade_deadlines,
    update_due_markdown,
    write_due_markdown,
)
from bb_sync.core.errors import BbSyncError
from conftest import file_snapshot, native_assignment, paper_entry, raise_timeout, sample_task

# 全量、筛选与失败预览


@pytest.mark.parametrize("command", ["run", "due"])
@pytest.mark.parametrize("failure", ["todo", "announcements", "parse", "missing_key"])
def test_partial_scan_preserves_file(cli, monkeypatch, command, failure, courses, previous):
    before = file_snapshot(previous)

    def todo(page, course, console):
        if course == courses[0]:
            return [sample_task(course, "新作业")]
        if failure == "todo":
            raise TimeoutError("主页超时")
        return []

    monkeypatch.setattr(service.scraper, "scrape_due_items", todo)
    if failure == "announcements":
        monkeypatch.setattr(service.scraper, "scrape_announcement_entries", raise_timeout)
    if failure == "parse":
        monkeypatch.setattr(service.scraper, "parse_announcement_due_items", raise_timeout)
    if failure == "missing_key":
        monkeypatch.setattr(service, "_load_announcements", lambda *a, **kw: {"_1_1": []})

    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    assert file_snapshot(previous) == before
    assert "未写入" in result.stderr and "新作业" in result.stderr
    assert "内容未变" not in result.stderr and "Congratulations" not in result.stderr
    payload = result.json()
    assert payload["due_complete"] is False
    assert payload["due_file_status"] == "skipped_incomplete"
    assert payload["failed"] == int(command == "due" and failure == "todo")
    if command == "due":
        assert payload["items"][0]["title"] == "新作业"
        assert (
            payload["announcement_failed"]
            == {"todo": 0, "announcements": 2, "parse": 2, "missing_key": 1}[failure]
        )


@pytest.mark.parametrize("command", ["run", "due"])
def test_subset_then_full_refresh(cli, command, previous):
    before = file_snapshot(previous)
    args = ["--json", command, "--root", str(previous.parent)]
    subset = cli([*args, "--course", "CSC5010"])
    assert file_snapshot(previous) == before
    assert subset.json()["due_file_status"] == "skipped_scope"
    assert "Congratulations" not in subset.stderr and "--root" in subset.stderr

    full = cli(args)
    assert full.json()["due_complete"] is True
    assert full.json()["due_file_status"] == "written"
    text = previous.read_text(encoding="utf-8")
    assert "期末论文" not in text and "Congratulations" in text and "保留纸质版" in text
    assert cli(args).json()["due_file_status"] == "unchanged"


@pytest.mark.parametrize("command", ["run", "due"])
def test_first_partial_scan_and_missing_filter(cli, monkeypatch, command, courses, tmp_path):
    args = ["--quiet", "--json", command, "--root", str(tmp_path)]
    missing = cli([*args, "--course", "CSC5010", "--course", "DDA5001"])
    assert not (tmp_path / "due.md").exists()
    assert "DDA5001" in missing.stderr and missing.json()["due_complete"] is False
    with monkeypatch.context() as patch:
        patch.setattr(service.scraper, "scrape_due_items", raise_timeout)
        partial = cli(args)
        assert not (tmp_path / "due.md").exists()
        assert "未写入" in partial.stderr and partial.json()["due_complete"] is False
    # 单独目录允许完整的单课同步，过滤代码忽略大小写和重复。
    scoped = [*args, "--course", "csc5010", "--course", "CSC5010"]
    assert cli(scoped).json()["due_file_status"] == "written"
    assert cli(scoped).json()["due_file_status"] == "unchanged"


@pytest.mark.parametrize("command", ["run", "due"])
def test_config_scope_then_restore(cli, monkeypatch, command, courses, previous, config_file):
    before = file_snapshot(previous)
    args = ["--json", command, "--root", str(previous.parent)]
    config_file.write_text("include: [CSC5010]\n", encoding="utf-8")
    assert cli(args).json()["due_file_status"] == "skipped_scope"
    config_file.write_text("include: [CSC5010, CEC5000, DDA5001]\n", encoding="utf-8")
    assert cli(args).json()["due_file_status"] == "skipped_incomplete"
    assert file_snapshot(previous) == before

    config_file.write_text("include: all\n", encoding="utf-8")
    monkeypatch.setattr(
        scraper,
        "scrape_due_items",
        lambda page, course, console: [
            sample_task(course, "期末论文" if course == courses[1] else "新作业")
        ],
    )
    assert cli(args).json()["due_file_status"] == "written"
    text = previous.read_text(encoding="utf-8")
    assert "新作业" in text and "保留纸质版" in text
    assert any(line.startswith("- [x]") and "期末论文" in line for line in text.splitlines())


def test_no_silent_roster_replacement(cli, courses, previous):
    before = file_snapshot(previous)
    courses[0] = Course("_3_1", "CSC5010")
    result = cli(["--json", "due", "--root", str(previous.parent)])
    assert file_snapshot(previous) == before
    assert result.json()["due_file_status"] == "skipped_scope"


def test_dry_run_and_total_failure(cli, monkeypatch, previous):
    before = file_snapshot(previous)
    args = ["--root", str(previous.parent)]
    preview = cli(["--json", "run", "--dry-run", *args])
    assert preview.json()["due_file_status"] == "dry_run"
    assert file_snapshot(previous) == before
    monkeypatch.setattr(service.scraper, "scrape_due_items", raise_timeout)
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", raise_timeout)
    monkeypatch.setattr(
        service.content, "scan_content_tree", lambda *a, **kw: ContentScan(errors=["网络超时"])
    )
    for flags in ([], ["--dry-run"]):
        result = cli(["--json", "run", *flags, *args])
        assert result.json()["due_complete"] is False
        assert "Congratulations" not in result.stderr
    failure = cli(["--json", "due", *args])
    assert failure.exit_code == 5 and failure.stdout == ""
    assert file_snapshot(previous) == before


# 旧清单与写入失败


def test_legacy_scope_and_manual_links(courses, previous):
    text = due.build_due_markdown(courses, [sample_task(courses[1], "旧版作业")])
    previous.write_text(text, encoding="utf-8")
    before = file_snapshot(previous)
    assert not due.write_due_markdown(previous, courses[:1], [])
    assert not due.write_due_markdown(previous, [courses[0], Course("_3_1", "DDA5001")], [])
    assert not due.write_due_markdown(previous, courses, [], failed=1)
    assert file_snapshot(previous) == before
    assert due.write_due_markdown(previous, courses, [])
    with previous.open("a", encoding="utf-8") as stream:
        stream.write(
            "\n"
            + due.build_due_markdown(
                [Course("_3_1", "DDA5001")], [sample_task(Course("_3_1", "DDA5001"), "手写区引用")]
            )
        )
    assert due.write_due_markdown(previous, courses, [sample_task(courses[0], "新增作业")])
    assert "手写区引用" in previous.read_text(encoding="utf-8")


@pytest.mark.parametrize("failure", ["read_text", "replace"])
def test_file_io_failure_preserves_previous(monkeypatch, courses, previous, failure):
    before = file_snapshot(previous)
    files = set(previous.parent.iterdir())
    with monkeypatch.context() as patch:
        patch.setattr(Path, failure, Mock(side_effect=PermissionError("拒绝访问")))
        with pytest.raises(BbSyncError, match="待办"):
            due.write_due_markdown(previous, courses, [])
    assert file_snapshot(previous) == before
    assert set(previous.parent.iterdir()) == files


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


# 正文缩减与目录归属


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


def test_cross_term_paths_are_stable(cli, courses, tmp_path, monkeypatch):
    courses[:] = [Course(f"_{i}_1", f"TST1001:Writing (Term {i})") for i in (1, 2)]
    notices = [{"posted_to": c.title, "title": f"Notice {c.bb_id}"} for c in courses]
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", lambda p: notices)
    shared = tmp_path / "TST1001_Writing" / "announcements.md"
    shared.parent.mkdir()
    shared.write_text("原有公告", encoding="utf-8")
    before = file_snapshot(shared)
    listing = cli(["--json", "course", "list"]).json()
    folders = {row["id"]: row["folder"] for row in listing}
    assert len(set(folders.values())) == 2
    args = ["--json", "run", "--root", str(tmp_path)]
    for _ in range(2):
        courses.reverse()
        result = cli(args)
        assert result.exit_code == 0, result.stderr
        for course in courses:
            assert course.slug == folders[course.bb_id]
            path = tmp_path / course.slug / "announcements.md"
            assert f"Notice {course.bb_id}" in path.read_text(encoding="utf-8")
        assert file_snapshot(shared) == before
    # 后续只读到一学期时仍复用已分配的独立目录。
    courses.pop()
    assert cli(args).exit_code == 0
    assert courses[0].slug == folders[courses[0].bb_id]
    assert file_snapshot(shared) == before


def test_ambiguous_course_never_overwritten_by_sibling(cli, courses, tmp_path, monkeypatch):
    first = "TST1001:Writing (Term 1)"
    second = "TST1001:Writing (Term 2)"
    courses[:] = [Course("_1_1", first), Course("_2_1", second), Course("_3_1", first)]
    notices = [{"posted_to": t, "title": f"Notice {t}"} for t in (first, second)]
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", lambda p: notices)
    shared = tmp_path / "TST1001_Writing" / "announcements.md"
    shared.parent.mkdir()
    shared.write_text("原有公告", encoding="utf-8")
    before = file_snapshot(shared)
    result = cli(["--json", "run", "--root", str(tmp_path)])
    assert result.json()["due_file_status"] == "skipped_incomplete"
    assert file_snapshot(shared) == before
    assert second in (tmp_path / courses[1].slug / "announcements.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("duplicate", ["Shared", "shared", "sub/../Shared"])
def test_custom_dir_conflict_before_writes(cli, courses, tmp_path, config_file, duplicate):
    config_file.write_text(
        f"include: all\ncourse_dirs:\n  CSC5010: Shared\n  CEC5000: {duplicate}\n", encoding="utf-8"
    )
    root = tmp_path / "out"
    result = cli(["--json", "run", "--root", str(root)])
    assert result.exit_code == 4
    assert "course_dirs" in result.stderr
    assert not list(root.iterdir())


@pytest.mark.parametrize("configured", [True, False])
def test_next_term_alone_does_not_replace_previous_announcements(
    cli, courses, tmp_path, monkeypatch, config_file, configured
):
    courses[:] = [Course("_2_1", "TST1001:Writing (Term 2)")]
    if configured:
        config_file.write_text(
            "include: all\ncourse_dirs:\n  TST1001: TST1001_Writing\n", encoding="utf-8"
        )
    notices = [{"posted_to": courses[0].title, "title": "Notice Term 2"}]
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", lambda p: notices)
    shared = tmp_path / "TST1001_Writing" / "announcements.md"
    shared.parent.mkdir()
    shared.write_text("# TST1001:Writing (Term 1) — 公告\n\n旧学期", encoding="utf-8")
    before = file_snapshot(shared)
    result = cli(["--json", "run", "--root", str(tmp_path)])
    assert file_snapshot(shared) == before
    if configured:
        assert result.exit_code == 4 and "course_dirs" in result.stderr
    else:
        assert result.exit_code == 0, result.stderr
        new_file = tmp_path / courses[0].slug / "announcements.md"
        assert "Notice Term 2" in new_file.read_text(encoding="utf-8")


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


def _body_scans(monkeypatch, course, bodies):
    calls = []

    def scan(page, current, **kwargs):
        if current != course:
            return ContentScan(pages=1)
        body = bodies[min(len(calls), len(bodies) - 1)]
        calls.append(body)
        return ContentScan(entries=[replace(paper_entry(course), body_text=body)], pages=1)

    monkeypatch.setattr(service.content, "scan_content_tree", scan)
    return calls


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


def _progress_task(course, text):
    [task] = service.parse_content_tasks([replace(paper_entry(course), body_text=text)], course)
    return task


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
    assert service._content_reduced(old, revised)
    assert not service._content_reduced(old, reordered)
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


# 跨课程复查与历史时间冲突


def _assignment_notice(course, n=1, *, day=27, clock=""):
    return dict(
        posted_to=course.title,
        title=f"Assignment {n}",
        body_markdown=f"Due December {day}, 2098{clock}.",
        posted_on="December 10, 2098",
    )


@pytest.fixture(params=["due", "run"])
def recheck_scan(request, cli, courses, tmp_path, monkeypatch):
    source = Mock()
    monkeypatch.setattr(scraper, "scrape_announcement_entries", source)
    command = request.param

    def invoke(*snapshots):
        source.reset_mock()
        source.side_effect = list(snapshots)
        result = cli(["--json", command, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        assert source.call_count == len(snapshots)
        return data, data["items" if command == "due" else "due_items"]

    return invoke, tmp_path / "due.md", command


@pytest.mark.parametrize("change", ["new", "new_sibling", "earlier", "later", "hour", "same"])
def test_global_recheck_checks_other_courses(recheck_scan, courses, change):
    invoke, path, command = recheck_scan
    a, b = courses
    lost = _assignment_notice(a)
    old = _assignment_notice(b, 2, day=29)
    first = [] if change == "new" else [old]
    assert invoke([lost, *first])[0]["due_complete"]
    revised = {
        "new": [_assignment_notice(b, 2)],
        "new_sibling": [old, _assignment_notice(b, 3)],
        "earlier": [_assignment_notice(b, 2)],
        "later": [_assignment_notice(b, 2, day=30)],
        "hour": [_assignment_notice(b, 2, day=29, clock=" at 17:00")],
        "same": [old],
    }[change]
    data, items = invoke(first, [lost, *revised])
    assert data["due_complete"]
    assert [c["announcement_rechecks"] for c in data["due_coverage"]] == [1, int(change != "same")]
    assert len(items) == len(revised) + 1
    rows = path.read_text(encoding="utf-8")
    for entry in revised:
        title = entry["title"]
        [item] = [i for i in items if i["course_id"] == b.bb_id and i["title"] == title]
        expected = entry["body_markdown"]
        assert item["due_date"] == "2098-12-" + expected.split()[2].strip(",")
        assert (item["due_time"] or "") == ("17:00" if "17:00" in expected else "")
        assert title in rows and expected.rstrip(".") in rows
        if command == "run":
            assert expected in (path.parent / b.slug / "announcements.md").read_text(
                encoding="utf-8"
            )
    before = file_snapshot(path)
    again, _ = invoke([lost, *revised])
    assert again["due_file_status"] == "unchanged" and file_snapshot(path) == before


@pytest.mark.parametrize("case", ["unknown", "lost_clock", "swapped", "ambiguous"])
def test_other_course_reduced_during_recheck_keeps_old_files(recheck_scan, courses, case):
    invoke, path, command = recheck_scan
    a, b = courses
    lost, old = _assignment_notice(a), _assignment_notice(b, 2, clock=" at 17:00")
    assert invoke([lost])[0]["due_complete"]
    before = file_snapshot(path)
    incoming = {
        "unknown": [dict(old, body_markdown="Details to follow.")],
        "lost_clock": [_assignment_notice(b, 2)],
        "swapped": [_assignment_notice(b, 3)],
        "ambiguous": [old, dict(_assignment_notice(b, 3), posted_to=f"{a.code} {b.code}")],
    }[case]
    doc, _ = invoke([old], [lost, *incoming])
    assert not doc["due_complete"] and doc["due_file_status"] == "skipped_incomplete"
    assert not doc["due_coverage"][1]["announcement_ok"]
    assert file_snapshot(path) == before
    if command == "run":
        assert not (path.parent / b.slug / "announcements.md").exists()


@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("ambiguous", [True, False], ids=["ambiguous-only", "empty"])
def test_global_recheck_distinguishes_ambiguous_from_empty(
    recheck_scan, courses, config_file, retired, ambiguous
):
    """另一门课触发复查。即使分组为空，也要区分同码歧义与确实未返回公告。"""
    invoke, path, command = recheck_scan
    old = Course("_1_1", "CSC5010: Writing (Term 1)")
    new = Course("_2_1", "CSC5010: Writing (Term 2)")
    other = Course("_3_1", "DDA5001")
    courses[:] = [old, new, other]
    if retired:
        config_file.write_text("include: all\nretired: ['_1_1']\n", encoding="utf-8")
    active = [new] if retired else [old, new]
    trigger = _assignment_notice(other, 7)
    welcome = [dict(posted_to=c.title, title="Welcome", body_markdown="Hello.") for c in active]
    assert invoke([trigger, *welcome])[0]["due_complete"]
    before = file_snapshot(path)
    raw = [path.parent / c.slug / "announcements.md" for c in active] if command == "run" else []
    saved = [file_snapshot(p) for p in raw]

    first = [_assignment_notice(c, n) for n, c in enumerate(active, 1)]
    revised = [trigger]
    if ambiguous:
        revised.append(dict(_assignment_notice(new, 3), posted_to=new.code))
    data, items = invoke(first, revised)
    coverage = {row["course_id"]: row for row in data["due_coverage"]}
    assert set(coverage) == {c.bb_id for c in [*active, other]}
    assert coverage[other.bb_id]["announcement_ok"]
    assert coverage[other.bb_id]["announcement_rechecks"] == 1
    assert sorted((i["course_id"], i["title"]) for i in items) == [
        *((c.bb_id, entry["title"]) for c, entry in zip(active, first, strict=True)),
        (other.bb_id, trigger["title"]),
    ]
    assert data["due_complete"] is not ambiguous
    for c in active:
        row = coverage[c.bb_id]
        assert row["announcement_ok"] is not ambiguous
        assert row["ambiguous_announcements"] == (["Assignment 3"] if ambiguous else [])
        if ambiguous:
            assert row["announcement_rechecks"] == 1
    if ambiguous:
        assert data["due_file_status"] == "skipped_incomplete"
        assert file_snapshot(path) == before
        assert [file_snapshot(p) for p in raw] == saved
    else:
        assert data["due_file_status"] == "written"
        for entry in first:
            assert entry["title"] in path.read_text(encoding="utf-8")
        for index, file in enumerate(raw):
            assert first[index]["title"] in file.read_text(encoding="utf-8")


@pytest.mark.parametrize("change", ["missing", "recover", "new_day", "new_time", "checked"])
def test_previous_announcement_time_requires_evidence(recheck_scan, courses, change):
    invoke, path, command = recheck_scan
    a = courses[0]
    old = _assignment_notice(a, clock=" at 17:00")
    first = _assignment_notice(a)
    assert invoke([old])[0]["due_complete"]
    if change == "checked":
        path.write_text(
            path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **"), encoding="utf-8"
        )
    prior = file_snapshot(path)
    announcement = path.parent / a.slug / "announcements.md"
    raw_prior = file_snapshot(announcement) if command == "run" else None
    snapshots = {
        "missing": [[first], [first]],
        "recover": [[first], [old]],
        "new_day": [[_assignment_notice(a, day=29)]],
        "new_time": [[_assignment_notice(a, clock=" at 19:00")]],
        "checked": [[first]],
    }[change]
    doc, items = invoke(*snapshots)
    assert doc["due_complete"] is (change != "missing")
    assert doc["due_coverage"][0]["announcement_rechecks"] == len(snapshots) - 1
    if change == "missing":
        assert doc["due_file_status"] == "skipped_incomplete" and file_snapshot(path) == prior
        if command == "run":
            assert file_snapshot(announcement) == raw_prior
    if change == "recover":
        assert file_snapshot(path) == prior and items[0]["due_time"] == "17:00"
    if change == "new_day":
        assert items[0]["due_date"] == "2098-12-29" and not items[0]["due_time"]
    if change == "new_time":
        assert items[0]["due_time"] == "19:00"


@pytest.mark.parametrize("new_detail", ["20:00", "23:59", None])
@pytest.mark.parametrize("still_dated", [False, True])
def test_prior_conflict_requires_fresh_detail(
    recheck_scan, courses, native_deadlines, new_detail, still_dated
):
    invoke, path, _ = recheck_scan
    a = courses[0]
    _, detail = native_deadlines
    initial = replace(detail.return_value, time="20:00", text="Dec 27, 2026 8:00 PM")
    original = detail.return_value
    detail.return_value = initial
    old = dict(
        _assignment_notice(a),
        posted_on="November 1, 2026",
        body_markdown="Please submit Assignment 1 by December 27 at 20:00.",
    )
    data, _ = invoke([old])
    assert data["date_conflicts"] == 1 and detail.call_count == 1
    before = file_snapshot(path)
    updated = dict(
        old,
        body_markdown=(
            "Please submit Assignment 1 via the submission link posted on Blackboard by December 27 at 20:00."
            if still_dated
            else "The submission link was posted on Blackboard."
        ),
    )
    detail.return_value = {"20:00": initial, "23:59": original, None: None}[new_detail]
    data, items = invoke([updated])
    assert detail.call_count == 2 and data["due_coverage"][0]["columns_used"] == 0
    # 公告保留 20:00 时，即使详情已改成 23:59，双方仍有冲突。只有确实丢失
    # 旧来源且其余日期一致时，才需阻止自动消除旧提示。
    if still_dated or new_detail == "20:00":
        assert data["due_complete"]
        if still_dated:
            assert any(
                e["source"] == "announcement" and e["time"] == "20:00"
                for e in items[0]["deadline_evidence"]
            )
        assert data["date_conflicts"] == 1 and items[0]["needs_review"]
        assert "20:00" in path.read_text(encoding="utf-8")
    else:
        assert not data["due_complete"] and file_snapshot(path) == before
    if new_detail == "23:59":
        resolved = dict(old, body_markdown="Please submit Assignment 1 by December 27 at 23:59.")
        data, items = invoke([resolved])
        assert (
            data["due_complete"] and not data["date_conflicts"] and items[0]["due_time"] == "23:59"
        )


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


# 重名、跨学期与勾选撤回

FIRST = Course("_1_1", "TST1001 Fall 2026")
SECOND = Course("_2_1", "TST1001 Fall 2027")
COURSES = [FIRST, SECOND]
DAY = date(2026, 10, 24)
OLD = DueItem(FIRST.bb_id, FIRST.code, FIRST.title, "Assignment 1", DAY, sources=("todo",))
ENTRY = replace(OLD, content_id="_11_1", kind="assignment", sources=("content",))
DISTINCT_TITLES = [
    ("Lab 1-2", "Lab 12"),
    ("Lab 1 2", "Lab 12"),
    ("Project C", "Project C++"),
    ("Project α", "Project β"),
    ("Project 甲", "Project 甲あ"),
    ("HW 1-2", "HW 12"),
    ("Assignment 5", "Homework assignment 4"),
]


def _mark(path: Path, index: int = 0, *, checked: bool = True) -> None:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    i = [i for i, s in enumerate(lines) if s.startswith("- [")][index]
    lines[i] = ("- [x]" if checked else "- [ ]") + lines[i][5:]
    path.write_text("".join(lines), encoding="utf-8")


def _checked(path: Path) -> list[str]:
    managed = path.read_text(encoding="utf-8").partition("<!-- bb-sync:end -->")[0]
    return [s for s in managed.splitlines() if s.startswith("- [x] **")]


def _grade_table(monkeypatch, course, rows):
    """只模拟浏览器里的原始成绩表，保留整表判重及无日期行处理。"""
    page = Mock()
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url)
    page.evaluate.return_value = rows
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: read_grade_deadlines(page, c) if c == course else [],
    )


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize(
    "case",
    [
        "stale",
        "missing",
        "duplicate",
        "active-namesake",
        "old-duplicate",
        "different-day",
        "different-title",
        "graded",
        "other-course",
    ],
)
def test_previous_standalone_grade_migrates_only_when_confirmed(
    cli, courses, monkeypatch, tmp_path, fixed_scan_day, command, case
):
    """旧清单未勾选的独立成绩行必须能在同课唯一核实，才可随旧学期过滤退出。"""
    course = Course("_1_1", "2026-27 Term 1 CSC5010")
    courses[0] = course
    path = tmp_path / "due.md"
    title = "Homework 1"
    stamp = DeadlineEvidence("grades", date(2026, 3, 1), "Due: 03/01/26")
    old = merge_grade_deadlines(course, [], [(title, stamp)])
    if case == "old-duplicate":
        old *= 2
    checked = sample_task(course, "已完成作业")
    assert write_due_markdown(path, courses, [*old, checked])
    _mark(path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n手写复习笔记\n")
    before = file_snapshot(path)
    assert title in before[0].decode() and "已完成作业" in _checked(path)[0]

    upcoming = {"status_text": "Upcoming", "published": "false", "has_grade": False}
    row = [title, stamp.text, upcoming]
    rows = {
        "stale": [row],
        "missing": [],
        "duplicate": [row, [title, "Due: None", upcoming]],
        "active-namesake": [row, [title, "Due: 12/28/26", upcoming]],
        "old-duplicate": [row],
        "different-day": [[title, "Due: 03/02/26", upcoming]],
        "different-title": [["Assignment 1", stamp.text, upcoming]],
        "graded": [[title, stamp.text, {**upcoming, "has_grade": True}]],
        "other-course": [row],
    }[case]
    if case == "other-course":
        courses[1] = Course("_2_1", "2026-27 Term 1 CEC5000")
    _grade_table(monkeypatch, courses[1] if case == "other-course" else course, rows)
    fresh = sample_task(course, "新作业")
    monkeypatch.setattr(
        scraper, "scrape_due_items", lambda p, c, console: [checked, fresh] if c == course else []
    )
    args = ["--json", command, "--root", str(tmp_path)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    coverage = data["due_coverage"][0]
    items = data["items" if command == "due" else "due_items"]
    assert any(i["title"] == fresh.title for i in items)
    if case not in {"stale", "graded"}:
        assert not coverage["grades_ok"] and data["due_file_status"] == "skipped_incomplete"
        assert file_snapshot(path) == before
        return

    assert data["due_complete"] and data["due_file_status"] == "written"
    assert coverage["grades_ok"] and coverage["grade_dates"] == int(case == "graded")
    assert coverage["page_retries"] == 0
    text = path.read_text(encoding="utf-8")
    assert fresh.title in text and "手写复习笔记" in text and checked.title in _checked(path)[0]
    assert (title in text) == (case == "graded")
    assert cli(args).json()["due_file_status"] == "unchanged"


@pytest.mark.parametrize("name", ["期末论文", "期末论文提交入口", "_期末论文"])
def test_manual_grade_cannot_date_undated_native(
    recheck_scan, courses, fixed_scan_day, native_deadlines, monkeypatch, name
):
    invoke, path, _ = recheck_scan
    course = courses[0]
    entry = native_assignment(course, title=course.code + name)
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(pages=1, entries=[entry] if c == course else []),
    )
    api, detail = native_deadlines
    [column] = api.return_value
    api.return_value = [
        replace(column, due_at=None, raw=""),
        replace(column, column_id="_99_1", content_id=""),
    ]
    detail.return_value = None
    _grade_table(
        monkeypatch, course, [[entry.title, "Due: None"], ["期末论文", "Due: Dec 27, 2026"]]
    )

    data, items = invoke([])
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and coverage["grade_dates"] == 1
    assert coverage["detail_pages"] == 1 and not coverage["columns_used"]
    assert detail.call_count == 1 and detail.call_args.args[-1] == entry.content_id
    assert len(items) == 2 and all(i["needs_review"] and i["review_reasons"] for i in items)
    [native] = [i for i in items if i["content_id"] == entry.content_id]
    [grade] = [i for i in items if not i["content_id"]]
    assert native["sources"] == ["content"] and not native["deadline_evidence"]
    assert native["due_date"] is None and native["due_time"] is None
    assert grade["sources"] == ["grades"] and grade["due_date"] == "2026-12-27"
    assert grade["due_time"] is None and not grade["date_conflict"]
    [evidence] = grade["deadline_evidence"]
    assert evidence["source"] == "grades" and evidence["date"] == grade["due_date"]
    blocks = path.read_text(encoding="utf-8").split("\n- [ ] ")[1:]
    assert len(blocks) == 2 and all("期末论文" in b for b in blocks)
    [original] = [b for b in blocks if entry.content_id in b]
    [candidate] = [b for b in blocks if "My Grades" in b]
    assert "2026-12-27" not in original and "2026-12-27" in candidate


@pytest.mark.parametrize(
    "checked", [{"todo"}, {"grades"}, {"todo", "grades"}], ids=["todo", "grades", "both"]
)
def test_same_day_grade_and_todo_keep_separate_checks(
    recheck_scan, courses, fixed_scan_day, monkeypatch, checked
):
    """仅凭重名和日期无法区分两条记录，调换成绩表顺序后仍按来源恢复勾选。"""
    invoke, path, _ = recheck_scan
    course = courses[0]
    name = "Assignment 1"
    tasks = scraper.parse_due_entries(
        [{"title": name, "due_text": "Due: Jan 12, 2027 16:00"}], course
    )
    monkeypatch.setattr(
        scraper, "scrape_due_items", lambda p, c, console: tasks if c == course else []
    )
    rows = [[name, "Due: Jan 12, 2027"], [name, "Due: None"]]
    _grade_table(monkeypatch, course, rows)

    def scan(expected):
        data, items = invoke([])
        assert data["due_complete"] and len(items) == 2
        blocks = path.read_text(encoding="utf-8").split("\n- [")[1:]
        assert len(blocks) == 2 and all(name in b for b in blocks)
        sources = ["grades" if "My Grades" in b else "todo" for b in blocks]
        assert set(sources) == {"todo", "grades"}
        assert {s for s, b in zip(sources, blocks, strict=True) if b.startswith("x]")} == expected
        assert all(i["title"] == name and i["due_date"] == "2027-01-12" for i in items)
        assert {(tuple(i["sources"]), i["due_time"], i["needs_review"]) for i in items} == {
            (("todo",), "16:00", False),
            (("grades",), None, True),
        }
        return sources

    initial = scan(set())
    for source in checked:
        _mark(path, initial.index(source))
    scan(checked)
    rows.reverse()
    scan(checked)


def _grade_candidate():
    return resolve_deadline(
        replace(OLD, due_date=None, sources=(), review_reasons=("成绩归属待确认",)),
        DeadlineEvidence("grades", DAY, "Due 10/24/26", grade_title_ambiguous=True),
    )


@pytest.mark.parametrize("checked", ["todo", "grades"])
@pytest.mark.parametrize("legacy", [False, True])
def test_grade_only_check_survives_reordered_identical_rows(tmp_path, legacy, checked):
    """两行连时刻都相同，旧版生成区与无边界清单均可用紧邻的来源行区分。"""
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    first = [OLD, grade]
    if legacy:
        path.write_text(build_due_markdown(COURSES, first, today=DAY), encoding="utf-8")
    else:
        assert write_due_markdown(path, COURSES, first, today=DAY)
    _mark(path, int(checked == "grades"))
    current = [grade, OLD]
    assert write_due_markdown(path, COURSES, current, today=DAY)
    text = path.read_text(encoding="utf-8")
    [line] = _checked(path)
    assert (line + "\n  - 来源 · My Grades" in text) == (checked == "grades")
    assert "旧勾选" not in text
    assert update_due_markdown(path, COURSES, current, today=DAY) == DueFileStatus.UNCHANGED
    _mark(path, int(checked == "todo"), checked=False)
    assert not write_due_markdown(path, COURSES, current, today=DAY)
    assert not _checked(path)


@pytest.mark.parametrize("target", ["todo", "content", "merged", "grades"])
def test_grade_only_check_never_transfers_between_sources(tmp_path, target):
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    combined = resolve_deadline(OLD, *grade.deadline_evidence)
    old = OLD if target == "grades" else grade
    new = {"todo": OLD, "content": ENTRY, "merged": combined, "grades": grade}[target]
    assert write_due_markdown(path, COURSES, [old], today=DAY)
    _mark(path)
    before = file_snapshot(path)
    preview = [new]
    assert (
        update_due_markdown(path, COURSES, preview, dry_run=True, today=DAY)
        == DueFileStatus.DRY_RUN
    )
    assert preview[0].needs_review and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [new], today=DAY)
    assert not _checked(path) and "旧勾选" in path.read_text(encoding="utf-8")
    assert not write_due_markdown(path, COURSES, [new], today=DAY)


@pytest.mark.parametrize("before,after", [(1, 2), (2, 1), (2, 2)])
def test_ambiguous_grade_only_check_isolated_from_todo(tmp_path, before, after):
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    assert write_due_markdown(path, COURSES, [OLD, *([grade] * before)], today=DAY)
    _mark(path)
    _mark(path, 1)
    tasks = [*([grade] * after), OLD]
    assert write_due_markdown(path, COURSES, tasks, today=DAY)
    [line] = _checked(path)
    assert line + "\n  - 来源 · My Grades" not in path.read_text(encoding="utf-8")
    assert not tasks[-1].needs_review
    assert all(any("旧勾选" in r for r in t.review_reasons) for t in tasks[:-1])
    assert not write_due_markdown(path, COURSES, tasks, today=DAY)


@pytest.mark.parametrize("confirmed", [False, True])
def test_checked_todo_needs_a_date_independent_of_grades(tmp_path, confirmed):
    path = tmp_path / "due.md"
    assert write_due_markdown(path, COURSES, [OLD], today=DAY)
    _mark(path)
    item = resolve_deadline(
        replace(ENTRY, due_date=DAY if confirmed else None),
        DeadlineEvidence("grades", DAY, "Due 10/24/26"),
    )
    assert write_due_markdown(path, COURSES, [item], today=DAY)
    assert bool(_checked(path)) == confirmed
    assert ("旧勾选" in path.read_text(encoding="utf-8")) != confirmed


@pytest.mark.parametrize("title", ["TST1001期末论文提交入口", "TST1001_期末论文"])
def test_standalone_grade_can_join_verified_native_by_original_title(tmp_path, title):
    path = tmp_path / "due.md"
    stamp = DeadlineEvidence("grades", DAY, "Due 10/24/26")
    rows = [(title, stamp)]
    assert write_due_markdown(path, COURSES, merge_grade_deadlines(FIRST, [], rows), today=DAY)
    [original] = service.parse_content_tasks([native_assignment(FIRST, title=title)], FIRST)
    [bound] = merge_grade_deadlines(FIRST, [original], rows)
    item = resolve_deadline(bound, DeadlineEvidence("columns", DAY, "10/24/26", "23:59"))
    assert item.title == "期末论文" and "grade_title" not in item.as_dict()
    assert write_due_markdown(path, COURSES, [item], today=DAY)
    assert update_due_markdown(path, COURSES, [item], today=DAY) == DueFileStatus.UNCHANGED


@pytest.mark.parametrize("case", ["duplicate", "seconds", "missing", "checked", "rescheduled"])
def test_protect_standalone_grade_occurrences_and_precision(tmp_path, case):
    path = tmp_path / "due.md"

    def grade(day, clock=""):
        return resolve_deadline(
            replace(OLD, due_date=None, sources=()),
            DeadlineEvidence("grades", day, str(day), clock),
        )

    later = DAY.replace(day=25)
    first = grade(DAY, "17:00:30")
    prior = [first]
    current = [first]
    if case == "duplicate":
        prior.append(first)
    elif case == "seconds":
        current = [grade(DAY, "17:00")]
    elif case == "missing":
        current = []
    elif case == "checked":
        prior.append(grade(later))
    else:
        current = [grade(later)]
    assert write_due_markdown(path, COURSES, prior, today=DAY)
    if case == "checked":
        _mark(path)
    before = file_snapshot(path)
    status = update_due_markdown(path, COURSES, current, today=DAY)
    if case == "rescheduled":
        assert status == DueFileStatus.WRITTEN
    else:
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before


@pytest.mark.parametrize("checked", ["todo", "grades", "neither"])
def test_grade_candidate_cannot_block_unique_content_migration(tmp_path, checked):
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    assert write_due_markdown(path, COURSES, [OLD, grade], today=DAY)
    if checked != "neither":
        _mark(path, int(checked == "grades"))
    tasks = [grade, ENTRY]
    assert write_due_markdown(path, COURSES, tasks, today=DAY)
    assert len(_checked(path)) == int(checked != "neither")
    if checked != "neither":
        assert (ENTRY.content_id in _checked(path)[0]) == (checked == "todo")
    assert "旧勾选" not in path.read_text(encoding="utf-8")
    assert not write_due_markdown(path, COURSES, tasks, today=DAY)


def test_checked_manual_todo_with_a_separate_grade_candidate(tmp_path):
    path = tmp_path / "due.md"
    manual = "- [x] **2026-10-24 截止项** — TST1001 Assignment 1\n"
    path.write_text(manual, encoding="utf-8")
    assert write_due_markdown(path, [FIRST], [OLD, _grade_candidate()], today=DAY)
    [line] = _checked(path)
    assert line + "\n  - 来源 · My Grades" not in path.read_text(encoding="utf-8")
    assert manual in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("checked", [False, True])
def test_split_previous_grade_date_respects_content_guard(tmp_path, checked):
    """之前曾借用成绩日期。拆分后保留旧文件供核对，已勾项只跟随原生 ID。"""
    path = tmp_path / "due.md"
    grade = _grade_candidate()
    empty = replace(ENTRY, due_date=None, review_reasons=(MISSING_DATE,))
    assigned = resolve_deadline(empty, *grade.deadline_evidence)
    assert assigned.due_date == DAY and write_due_markdown(path, COURSES, [assigned], today=DAY)
    if checked:
        _mark(path)
    before = file_snapshot(path)
    status = update_due_markdown(path, COURSES, [empty, grade], today=DAY)
    if checked:
        assert status == DueFileStatus.WRITTEN
        [line] = _checked(path)
        assert ENTRY.content_id in line and "日期未知" in line
    else:
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before


@pytest.mark.parametrize(("title", "other"), DISTINCT_TITLES)
def test_checkbox_cannot_transfer_via_transient_content_link(tmp_path, title, other):
    """先勾 To Do，下一次两项共存，最后只剩另一份原生作业。"""
    path = tmp_path / "due.md"
    todo = replace(OLD, title=title)
    entry = replace(ENTRY, title=other, provider="blackboard")
    assert write_due_markdown(path, [FIRST], [todo], today=DAY)
    _mark(path)
    both = merge_due_items([todo], [], [entry])
    assert write_due_markdown(path, [FIRST], both, today=DAY)
    [checked] = _checked(path)
    assert checked.endswith(title) and both == [todo, entry]
    assert write_due_markdown(path, [FIRST], merge_due_items([], [], [entry]), today=DAY)
    assert not _checked(path)
    assert f"{other} <!-- bb-sync:item _1_1 _11_1 -->" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(("title", "other"), DISTINCT_TITLES)
def test_grade_cannot_resolve_a_different_tasks_missing_date(title, other):
    entry = replace(ENTRY, title=title, due_date=None, review_reasons=(MISSING_DATE,))
    stamp = DeadlineEvidence("grades", DAY, "Due 10/24/26")
    task, separate = merge_grade_deadlines(FIRST, [entry], [(f"{FIRST.code}_{other}", stamp)])
    assert task == entry and task.needs_review
    assert separate.sources == ("grades",) and separate.needs_review
    assert separate.due_date == DAY and separate.deadline_evidence == (stamp,)


@pytest.mark.parametrize(("title", "other"), DISTINCT_TITLES)
def test_same_day_notice_is_not_an_alias_by_date_or_number_alone(title, other):
    todo = replace(OLD, title=title)
    stamp = DeadlineEvidence("announcement", DAY, "截止时间为 17:00", "17:00")
    notice = replace(
        OLD, title=other, kind="assignment", sources=("announcement",), deadline_evidence=(stamp,)
    )
    assert merge_due_items([todo], [notice]) == [todo, notice]
    first = replace(notice, title=title)
    assert merge_due_items([], [first, notice]) == [first, notice]


@pytest.mark.parametrize(
    ("title", "other"),
    [
        ("Assignment1", "Assignment 1"),
        ("Homework assignment 01", "HW #1"),
        (
            "Final Project – Final Report and Source Code",
            "Final Project – Final Report and Source Code",
        ),
    ],
)
def test_unambiguous_titles_keep_identity_across_sources(tmp_path, title, other):
    path = tmp_path / "due.md"
    todo = replace(OLD, title=title)
    assert write_due_markdown(path, [FIRST], [todo], today=DAY)
    _mark(path)
    entry = replace(ENTRY, title=other)
    notice = replace(OLD, title=other, kind="assignment", sources=("announcement",))
    merged = merge_due_items([todo], [notice], [entry])
    stamp = DeadlineEvidence("grades", DAY, "Due 10/24/26")
    [item] = merge_grade_deadlines(FIRST, merged, [(f"{FIRST.code}_{other}", stamp)])
    assert item.sources == ("todo", "announcement", "content", "grades")
    assert not item.aliases and not item.needs_review
    assert write_due_markdown(path, [FIRST], [item], today=DAY)
    [checked] = _checked(path)
    assert checked.endswith(f"{title} <!-- bb-sync:item _1_1 _11_1 -->")


def test_legacy_alias_requires_review_and_excludes_ranges():
    todo = replace(OLD, title="Assignment 5", sources=())
    notice = replace(todo, title="Homework assignment 4", kind="assignment")
    [legacy] = merge_due_items([todo], [notice])
    assert legacy.aliases == (notice.title,) and legacy.needs_review
    for labeled in (replace(todo, sources=("todo",)), replace(todo, due_text="Due 10/24/26")):
        assert merge_due_items([labeled], [notice]) == [labeled, notice]
    for other in ("Assignment 4", "Assignment 1-2", "HW 3"):
        task = replace(notice, title=other)
        assert merge_due_items([todo], [task]) == [todo, task]


@pytest.mark.parametrize("title", ["TST1001αPaper", "TST1001--αPaper"])
def test_grade_prefix_must_have_a_clear_separator(title):
    task = replace(ENTRY, title="αPaper", due_date=None, review_reasons=(MISSING_DATE,))
    stamp = DeadlineEvidence("grades", DAY, "Due 10/24/26")
    result, separate = merge_grade_deadlines(FIRST, [task], [(title, stamp)])
    assert result == task and separate.sources == ("grades",)


def test_unresolved_todo_evidence_remains_visible_in_markdown():
    stamp = DeadlineEvidence("todo", None, "Due Q4 or 25:00")
    task = replace(
        OLD,
        due_date=None,
        deadline_evidence=(stamp,),
        review_reasons=("To Do 的日期待确认",),
    )
    assert f"To Do · {stamp.text}" in build_due_markdown([FIRST], [task], today=DAY)


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("same_date", [True, False])
@pytest.mark.parametrize("content", [True, False])
def test_checked_course_id_cannot_follow_course_code(tmp_path, legacy, same_date, content):
    path = tmp_path / "due.md"
    if legacy:
        path.write_text(build_due_markdown(COURSES, [OLD], today=DAY), encoding="utf-8")
    else:
        write_due_markdown(path, COURSES, [OLD], today=DAY)
    _mark(path)
    target = replace(
        ENTRY if content else OLD,
        course_id=SECOND.bb_id,
        course_title=SECOND.title,
        due_date=DAY if same_date else DAY.replace(year=2027),
    )
    before = path.read_bytes()
    preview = [target]
    assert update_due_markdown(path, COURSES, preview, dry_run=True) == DueFileStatus.DRY_RUN
    assert before == path.read_bytes() and preview[0].needs_review
    assert write_due_markdown(path, COURSES, [target], today=DAY)
    assert not _checked(path) and "旧勾选" in path.read_text(encoding="utf-8")
    # 旧行已消失，第二次刷新不能抹去尚未核对的提示。
    assert not write_due_markdown(path, COURSES, [target], today=DAY)
    _mark(path)
    assert write_due_markdown(path, COURSES, [target], today=DAY)
    assert len(_checked(path)) == 1 and "旧勾选" not in path.read_text(encoding="utf-8")


def test_exact_course_and_alias_wins_over_other_term(tmp_path):
    path = tmp_path / "due.md"
    write_due_markdown(path, COURSES, [OLD], today=DAY)
    _mark(path)
    # 两门同代码、同日期、同标题的课，课程链接足以消歧。
    same = replace(ENTRY, title="HW1")
    other = replace(same, course_id=SECOND.bb_id, course_title=SECOND.title)
    write_due_markdown(path, COURSES, [other, same], today=DAY)
    [line] = _checked(path)
    assert "<!-- bb-sync:item _1_1 _11_1 -->" in line
    assert not write_due_markdown(path, COURSES, [other, same], today=DAY)


@pytest.mark.parametrize("scenario", ["other-id", "two-new", "two-old", "date", "unknown"])
def test_ambiguous_migration_never_marks_a_task(tmp_path, scenario):
    path = tmp_path / "due.md"
    old = [ENTRY if scenario == "other-id" else OLD]
    if scenario == "two-old":
        old.append(replace(OLD, due_date=DAY.replace(day=25)))
    write_due_markdown(path, COURSES, old, today=DAY)
    _mark(path)
    tasks = [replace(ENTRY, content_id="_22_1")]
    if scenario == "two-new":
        tasks.append(ENTRY)
    elif scenario == "two-old":
        # 旧清单还有另一项未完成，先保护两行。确认两项都完成后再验证勾选归属。
        before = file_snapshot(path)
        status = update_due_markdown(path, COURSES, tasks, today=DAY)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
        assert len(_checked(path)) == 1 and "- [ ] **2026-10-25**" in before[0].decode()
        _mark(path, 1)
    elif scenario == "date":
        tasks[0] = replace(tasks[0], due_date=DAY.replace(year=2027))
    elif scenario == "unknown":
        tasks[0] = replace(tasks[0], due_date=None)
    assert write_due_markdown(path, COURSES, tasks, today=DAY)
    assert not _checked(path) and all(t.needs_review for t in tasks)


@pytest.mark.parametrize(
    ("title", "other", "kind"),
    [
        ("Lecture 5 Quiz 1", "Lecture 5 Quiz 2", "quiz"),
        ("Quiz（1）", "Quiz（2）", "quiz"),
        ("Final Exam", "Midterm Exam", "exam"),
        ("Final Exam", "Final Exam Reminder", "exam"),
        ("Assignment 1", "Lab 1", "task"),
        ("Project 1", "Assignment 1", "task"),
    ],
)
def test_only_whole_task_matches(tmp_path, title, other, kind):
    path = tmp_path / "due.md"
    tasks = [replace(OLD, title=s, kind=kind) for s in (title, other)]
    write_due_markdown(path, COURSES, tasks, today=DAY)
    _mark(path)
    assert not write_due_markdown(path, COURSES, tasks, today=DAY)
    assert len(_checked(path)) == 1


@pytest.mark.parametrize("mode", ["missing-date", "wrong-date", "multiple-courses", "content"])
def test_manual_task_with_insufficient_identity_stays_open(tmp_path, mode):
    path = tmp_path / "due.md"
    day = "2027-10-24" if mode == "wrong-date" else str(DAY)
    prefix = "" if mode == "missing-date" else f"**{day} 截止项** — "
    manual = f"- [x] {prefix}TST1001 Homework 1（已提前完成）。\n"
    path.write_text(manual, encoding="utf-8")
    courses = COURSES if mode == "multiple-courses" else [FIRST]
    items = [ENTRY if mode == "content" else OLD]
    assert write_due_markdown(path, courses, items, today=DAY)
    assert not _checked(path) and items[0].needs_review
    assert manual in path.read_text(encoding="utf-8")


def test_uncheck_overrides_old_manual_record_and_outside_markers(tmp_path):
    path = tmp_path / "due.md"
    manual = "- [x] **2026-10-24 截止项** — TST1001 Assignment 1\n"
    path.write_text(manual, encoding="utf-8")
    write_due_markdown(path, [FIRST], [OLD], today=DAY)
    assert len(_checked(path)) == 1
    _mark(path, checked=False)
    assert not write_due_markdown(path, [FIRST], [OLD], today=DAY)
    assert not _checked(path)
    copy = build_due_markdown([FIRST], [ENTRY], today=DAY).replace("- [ ] **", "- [x] **")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(copy)
    assert write_due_markdown(path, [FIRST], [ENTRY], today=DAY)
    assert not _checked(path)


def test_step_keeps_course_and_content_identity(tmp_path):
    path = tmp_path / "due.md"
    first = replace(ENTRY, deliverables=("交报告", "交幻灯片"))
    second = replace(first, course_id=SECOND.bb_id, course_title=SECOND.title)
    write_due_markdown(path, COURSES, [first, second], today=DAY)
    _mark(path)
    text = path.read_text(encoding="utf-8").replace("  - [ ] 交报告", "  - [x] 交报告", 1)
    path.write_text(text, encoding="utf-8")
    revised = replace(
        first, title="新版报告", due_date=DAY.replace(day=25), deliverables=("提交纸质版", "交报告")
    )
    write_due_markdown(path, COURSES, [second, revised], today=DAY)
    [row] = _checked(path)
    assert "新版报告" in row
    text = path.read_text(encoding="utf-8")
    assert text.count("  - [x]") == 1 and text.index("新版报告") < text.index("  - [x] 交报告")


# 跨学期及同日场次的勾选


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("manual", [False, True], ids=["old-todo", "manual-no-id"])
def test_checkbox_never_moves_across_terms(cli, command, courses, tmp_path, monkeypatch, manual):
    """两门同代码的课仍在扫描范围内，旧课程勾选和无归属的手写记录都不能自动完成新作业。"""
    courses[:] = [Course("_1_1", "TST1001 Fall 2097"), Course("_2_1", "TST1001 Fall 2098")]
    old, new = courses
    path = tmp_path / "due.md"
    if manual:
        saved = "- [x] TST1001 Assignment 1\n"
    else:
        [prior] = scraper.parse_due_entries(
            [{"title": "Assignment 1", "due_text": "Due 10/24/2097"}], old
        )
        assert due.write_due_markdown(path, courses, [prior])
        saved = path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **", 1)
    note = "## 我的笔记\n本学期需重新提交。\n"
    path.write_text(saved + "\n" + note, encoding="utf-8")

    entry = ContentEntry(new.bb_id, "_88_1", "Assignment 1", "Due October 24, 2098.", "")
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(entries=[entry] if c == new else [], pages=1),
    )
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert data["due_complete"] and data["due_file_status"] == "written"
    assert {r["course_id"] for r in data["due_coverage"]} == {old.bb_id, new.bb_id}
    [task] = data["items" if command == "due" else "due_items"]
    assert (task["course_id"], task["content_id"], task["due_date"]) == (
        new.bb_id,
        entry.content_id,
        "2098-10-24",
    )
    managed, manual_notes = path.read_text(encoding="utf-8").split("<!-- bb-sync:end -->")
    assert note in manual_notes
    if manual:
        assert saved in manual_notes
    assert "- [ ] **2098-10-24**" in managed and "- [x] **" not in managed
    assert task["needs_review"] and task["review_reasons"] and data["review_count"] == 1
    assert "待核对" in managed


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("notice_title", ["Quiz 2", "Quiz 1"])
def test_same_day_quiz_checks_stay_independent(
    cli, command, courses, tmp_path, monkeypatch, notice_title
):
    """同日的 To Do 和测验公告各有自己的勾选，重复公告只保留一次。"""
    courses[:] = [Course("_1_1", "TST1001")]
    [course] = courses
    todo = scraper.parse_due_entries([{"title": "Quiz 1", "due_text": "Due 04/15/2098"}], course)
    notice = {
        "posted_to": course.title,
        "title": notice_title,
        "body": f"{notice_title} will be held on April 15, 2098.",
    }
    monkeypatch.setattr(scraper, "scrape_due_items", lambda *a: todo)
    monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda p: [notice, dict(notice)])

    args = ["--json", command, "--root", str(tmp_path)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    items = data["items" if command == "due" else "due_items"]
    assert data["due_complete"] and len(items) == 2
    assert {(t["kind"], t["title"], t["due_date"], tuple(t["sources"])) for t in items} == {
        ("task", "Quiz 1", "2098-04-15", ("todo",)),
        ("quiz", notice_title, "2098-04-15", ("announcement",)),
    }
    path = tmp_path / "due.md"
    text = path.read_text(encoding="utf-8")
    rows = [s for s in text.splitlines() if s.startswith("- [ ] **")]
    assert len(rows) == 2 and rows[0] != rows[1]
    for row in rows:
        path.write_text(text.replace(row, row.replace("[ ]", "[x]", 1), 1), encoding="utf-8")
        before = file_snapshot(path)
        refresh = cli(args)
        assert refresh.exit_code == 0, refresh.stderr
        assert refresh.json()["due_file_status"] == "unchanged"
        assert file_snapshot(path) == before


# 未勾选的纯 To Do


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("outcome", ["missing", "empty", "recovered", "undated", "timeout"])
def test_missing_todo_rechecks_one_course(cli, command, outcome, courses, tmp_path, monkeypatch):
    path = tmp_path / "due.md"
    course = courses[0]
    first, second = scraper.parse_due_entries(
        [{"title": f"HW {n}", "due_text": "Due 04/15/2098"} for n in (1, 2)], course
    )
    path.write_text("手写笔记\n", encoding="utf-8")
    write_due_markdown(path, courses, [first, second])
    _mark(path)
    before = file_snapshot(path)
    calls = []

    def read(page, c, console):
        calls.append(c.bb_id)
        if c != course or outcome == "empty":
            return []
        if outcome == "undated":
            return [first, replace(second, due_date=None, due_text="TBD", deadline_evidence=())]
        if calls.count(c.bb_id) == 2:
            if outcome == "timeout":
                raise_timeout()
            if outcome == "recovered":
                return [first, second]
        return [first]

    monkeypatch.setattr(scraper, "scrape_due_items", read)
    args = ["--json", command, "--root", str(tmp_path)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    row, other = data["due_coverage"]
    assert calls == [course.bb_id, course.bb_id, courses[1].bb_id]
    assert row["page_retries"] == 1 and other["page_retries"] == 0 and other["todo_ok"]
    assert file_snapshot(path) == before and "Congratulations" not in result.stderr
    if outcome == "recovered":
        assert data["due_complete"] and data["due_file_status"] == "unchanged"
        assert row["todo_ok"] and not row["todo_error"]
        return
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert not row["todo_ok"] and row["todo_error"]
    if command == "due":
        assert data["failed"] == 1
    if outcome != "timeout":
        assert "HW 2" in row["todo_error"] and "旧清单" in result.stderr
    preview = data["items" if command == "due" else "due_items"]
    assert len(preview) == {"empty": 0, "undated": 2}.get(outcome, 1)
    # 确认已撤下时可自行勾选，下一次同步不再冻结。
    _mark(path, 1)
    calls.clear()
    assert cli(args).json()["due_complete"]
    assert calls == [c.bb_id for c in courses] and "手写笔记" in path.read_text(encoding="utf-8")


def test_todo_rechecks_managed_scope_and_duplicate_counts(tmp_path):
    path = tmp_path / "due.md"
    same = replace(OLD, due_date=DAY.replace(day=25))
    assert write_due_markdown(path, COURSES, [OLD, same], today=DAY)
    before = file_snapshot(path)
    assert update_due_markdown(path, COURSES, [OLD], today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE
    assert file_snapshot(path) == before
    _mark(path)
    before = file_snapshot(path)
    for item in (
        OLD,
        replace(same, course_id=SECOND.bb_id),
        replace(same, kind="quiz", sources=("announcement",)),
        replace(same, sources=("grades",)),
        replace(same, title="Assignment 1-2"),
    ):
        status = update_due_markdown(path, COURSES, [item], today=DAY, dry_run=True)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [same], today=DAY)
    assert not _checked(path)
    assert write_due_markdown(path, COURSES, [], today=DAY.replace(day=26))


@pytest.mark.parametrize(
    "target", [ENTRY, replace(ENTRY, content_id="", sources=("announcement",)), OLD]
)
def test_todo_allows_unique_migration_and_reschedule(tmp_path, target):
    path = tmp_path / "due.md"
    assert write_due_markdown(path, COURSES, [OLD], today=DAY)
    revised = replace(target, title="HW #01", due_date=DAY.replace(day=26))
    assert write_due_markdown(path, COURSES, [revised], today=DAY)
    assert not _checked(path)


@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize(
    "target", [ENTRY, replace(ENTRY, content_id="", sources=("announcement",))]
)
def test_todo_migration_cannot_reuse_checked_or_past_row(tmp_path, target, checked):
    path = tmp_path / "due.md"
    later = DAY.replace(day=25)
    assert write_due_markdown(path, COURSES, [OLD, replace(OLD, due_date=later)], today=DAY)
    if checked:
        _mark(path)
    before = file_snapshot(path)
    today = DAY if checked else later
    status = update_due_markdown(path, COURSES, [target], today=today)
    assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [replace(target, due_date=later)], today=today)


@pytest.mark.parametrize(("old", "new"), [("23:59", ""), ("23:59:59", "23:59")])
def test_todo_clock_precision_survives_same_day_refresh(tmp_path, old, new):
    path = tmp_path / "due.md"

    def task(clock):
        return scraper.parse_due_entries(
            [{"title": OLD.title, "due_text": f"Due 10/24/2026 {clock}"}], FIRST
        )[0]

    assert write_due_markdown(path, COURSES, [task(old)], today=DAY)
    before = file_snapshot(path)
    # 成绩页补足了同一时刻，也不能据此判定 To Do 本身已读全。
    grade = DeadlineEvidence("grades", DAY, f"10/24/2026 {old}", old)
    for item in (task(new), resolve_deadline(task(new), grade), ENTRY):
        status = update_due_markdown(path, COURSES, [item], today=DAY)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [task("17:00:00")], today=DAY)
    assert write_due_markdown(
        path, COURSES, [replace(OLD, due_date=DAY.replace(day=25))], today=DAY
    )


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("retired", ["checked", "past"])
def test_grade_date_cannot_replace_missing_todo(
    cli, command, retired, courses, tmp_path, monkeypatch
):
    """仅剩日期待定的同名行。成绩页补出的显示日期不能证明原 To Do 还在。"""
    courses[:] = courses[:1]
    [course] = courses
    pending, unknown, past = scraper.parse_due_entries(
        [{"title": "Lab", "due_text": t} for t in ("Due 04/25/2098", "Due TBD", "Due 04/15/2020")],
        course,
    )
    path = tmp_path / "due.md"
    assert write_due_markdown(path, courses, [pending, unknown if retired == "checked" else past])
    if retired == "checked":
        _mark(path, 1)
        assert "日期未知" in _checked(path)[0]
    before = file_snapshot(path)
    grade = DeadlineEvidence("grades", pending.due_date, pending.due_text)
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [("Lab", grade)])
    monkeypatch.setattr(scraper, "scrape_due_items", lambda *a: [unknown])
    args = ["--json", command, "--root", str(tmp_path)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [row] = data["due_coverage"]
    [preview] = data["items" if command == "due" else "due_items"]
    assert preview["sources"] == ["todo", "grades"] and preview["due_date"] == "2098-04-25"
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert row["page_retries"] == 1 and not row["todo_ok"] and "Lab" in row["todo_error"]
    assert file_snapshot(path) == before
    # To Do 本身提供同一个日期，允许正常更新。
    monkeypatch.setattr(scraper, "scrape_due_items", lambda *a: [pending])
    assert cli(args).json()["due_complete"] and not _checked(path)


@pytest.mark.parametrize("clock", ["", "23:59:59"])
def test_todo_migration_requires_exact_day_not_window_start(tmp_path, clock):
    path = tmp_path / "due.md"
    task = replace(OLD, due_date=DAY.replace(day=26), due_time=clock)
    window = replace(ENTRY, due_date=None, due_window=(DAY.replace(day=25), DAY.replace(day=28)))
    assert write_due_markdown(path, COURSES, [task], today=DAY)
    before = file_snapshot(path)
    status = update_due_markdown(path, COURSES, [window], today=DAY)
    assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    precise = replace(window, due_date=task.due_date, due_time=clock)
    assert write_due_markdown(path, COURSES, [precise], today=DAY)


@pytest.mark.parametrize("checked", ["Assignment 1", "HW 1"])
def test_todo_same_day_alias_cannot_borrow_checked_clock(tmp_path, checked):
    path = tmp_path / "due.md"
    tasks = scraper.parse_due_entries(
        [
            {"title": title, "due_text": "Due 10/24/2026 23:59:59"}
            for title in ("Assignment 1", "HW 1")
        ],
        FIRST,
    )
    assert write_due_markdown(path, COURSES, tasks, today=DAY)
    index = 0 if checked == "Assignment 1" else 1
    _mark(path, index)
    assert _checked(path)[0].endswith(checked)
    before = file_snapshot(path)
    done, pending = tasks[index], tasks[1 - index]
    truncated = replace(pending, due_time="", due_text="Due 10/24/2026", deadline_evidence=())
    for rows in ([done], [done, truncated], [truncated, done]):
        status = update_due_markdown(path, COURSES, rows, today=DAY)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [pending], today=DAY)
    assert not _checked(path) and pending.title in path.read_text(encoding="utf-8")


def test_todo_rescheduled_alias_preserves_the_pending_identity(tmp_path):
    path = tmp_path / "due.md"
    active = replace(OLD, title="HW 1", due_date=DAY.replace(day=26))
    assert write_due_markdown(path, COURSES, [OLD, active], today=DAY)
    _mark(path)
    before = file_snapshot(path)
    for changed in (active.due_date, DAY.replace(day=27)):
        status = update_due_markdown(path, COURSES, [replace(OLD, due_date=changed)], today=DAY)
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [replace(active, due_date=DAY)], today=DAY)
    assert not _checked(path)


def test_todo_unknown_dates_remain_distinct(tmp_path):
    path = tmp_path / "due.md"
    items = scraper.parse_due_entries(
        [{"title": "Lab", "due_text": text} for text in ("Due TBD", "Due Pending")], FIRST
    )
    assert len(items) == 2 and write_due_markdown(path, COURSES, items, today=DAY)
    assert update_due_markdown(path, COURSES, items, today=DAY) == DueFileStatus.UNCHANGED
    assert (
        update_due_markdown(path, COURSES, items[:1], today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE
    )


def test_todo_history_checks_all_conflicting_clocks(tmp_path):
    path = tmp_path / "due.md"
    rows = [{"title": "Lab", "due_text": f"Due 10/24/2026 {t}"} for t in ("17:00", "18:00")]
    both = scraper.parse_due_entries(rows, FIRST)
    assert both[0].date_conflict and write_due_markdown(path, COURSES, both, today=DAY)
    assert update_due_markdown(path, COURSES, both, today=DAY) == DueFileStatus.UNCHANGED
    one = scraper.parse_due_entries(rows[:1], FIRST)
    assert update_due_markdown(path, COURSES, one, today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE


def test_migration_cannot_borrow_the_entire_grade_deadline(tmp_path):
    path = tmp_path / "due.md"
    assert write_due_markdown(path, COURSES, [OLD], today=DAY)
    grade = DeadlineEvidence("grades", DAY, "Due 10/24/2026")
    only_grade = resolve_deadline(replace(ENTRY, due_date=None), grade)
    assert only_grade.due_date == DAY
    assert (
        update_due_markdown(path, COURSES, [only_grade], today=DAY)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )
    assert write_due_markdown(path, COURSES, [resolve_deadline(ENTRY, grade)], today=DAY)


@pytest.mark.parametrize("kind", ["quiz", "exam"])
def test_same_title_event_does_not_block_todo_migration(tmp_path, kind):
    path = tmp_path / "due.md"
    task = replace(OLD, title="Quiz 1" if kind == "quiz" else "Exam 1")
    event = replace(task, kind=kind, sources=("announcement",))
    assert write_due_markdown(path, COURSES, [task, event], today=DAY)
    before = file_snapshot(path)
    status = update_due_markdown(path, COURSES, [event], today=DAY)
    assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    entry = replace(ENTRY, title=task.title)
    assert write_due_markdown(path, COURSES, [event, entry], today=DAY)
    assert not _checked(path) and path.read_text(encoding="utf-8").count(task.title) == 2


def test_undated_todo_is_not_replaced_by_existing_entry_or_ignored_as_manual(tmp_path):
    path = tmp_path / "due.md"
    task = replace(OLD, title="报告_[A]", due_date=None, due_text="Due (TBD)")
    entry = replace(ENTRY, title=task.title)
    assert write_due_markdown(path, COURSES, [task, entry], today=DAY)
    before = file_snapshot(path)
    assert (
        update_due_markdown(path, COURSES, [entry], today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE
    )
    assert file_snapshot(path) == before
    assert write_due_markdown(path, COURSES, [entry, replace(task, due_date=DAY)], today=DAY)
    manual = build_due_markdown(COURSES, [replace(OLD, title="附录")], today=DAY)
    with path.open("a", encoding="utf-8") as f:
        f.write(manual)
    assert write_due_markdown(path, COURSES, [entry], today=DAY.replace(day=25))
    assert "附录" in path.read_text(encoding="utf-8")


# 没有内容 ID 的多来源作业


@pytest.fixture(params=["due", "run"])
def mixed_scan(request, cli, courses, previous, monkeypatch, fixed_scan_day):
    """第一门课按来源提供截止日，另一门课始终保留已勾选的期末论文。"""
    course, other = courses
    command = request.param

    def scan(status, **days):
        def todos(page, c, console):
            if c == other:
                return [sample_task(c, "期末论文")]
            if "todo" not in days:
                return []
            row = {"title": "Assignment 1", "due_text": f"Due 12/{days['todo']}/2098 22:00"}
            return scraper.parse_due_entries([row], c)

        notices = []
        if "announcement" in days:
            notices.append(_assignment_notice(course, day=days["announcement"], clock=" at 22:00"))
        grades = []
        if "grades" in days:
            day = days["grades"]
            stamp = DeadlineEvidence("grades", date(2098, 12, day), f"Due 12/{day}/2098")
            grades.append(("Assignment 1", stamp))
        monkeypatch.setattr(scraper, "scrape_due_items", todos)
        monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda page: notices)
        monkeypatch.setattr(
            service.deadlines, "read_grade_deadlines", lambda p, c: grades if c == course else []
        )
        before = file_snapshot(previous)
        result = cli(["--json", command, "--root", str(previous.parent)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        items = data["items" if command == "due" else "due_items"]
        titles = sorted(i["title"] for i in items)
        assert titles == (["Assignment 1", "期末论文"] if days else ["期末论文"])
        conflict = len(set(days.values())) > 1
        assert data["date_conflicts"] == int(conflict)
        if days:
            [item] = [i for i in items if i["course_id"] == course.bb_id]
            assert not item["content_id"] and item["date_conflict"] is conflict
            assert set(item["sources"]) == set(days)
            assert {(e["source"], e["date"]) for e in item["deadline_evidence"]} == {
                (source, f"2098-12-{day}") for source, day in days.items()
            }
        assert data["due_file_status"] == status
        assert data["due_complete"] is (status != "skipped_incomplete")
        if status != "written":
            assert file_snapshot(previous) == before
        if status == "skipped_incomplete":
            assert "未写入" in result.stderr and "Congratulations" not in result.stderr
        assert "期末论文" in _checked(previous)[0]
        text = previous.read_text(encoding="utf-8")
        assert "保留纸质版" in text
        if days and status == "written":
            assert any(s.startswith("- [ ] **") and "Assignment 1" in s for s in text.splitlines())

    return scan


@pytest.mark.parametrize(
    ("left", "right", "day", "remaining"),
    [
        ("todo", "announcement", 26, None),
        ("todo", "grades", 27, None),
        ("announcement", "grades", 26, None),
        ("todo", "announcement", 27, "todo"),
        ("todo", "announcement", 27, "announcement"),
        ("todo", "grades", 27, "todo"),
        ("todo", "grades", 27, "grades"),
        ("announcement", "grades", 27, "announcement"),
        ("announcement", "grades", 27, "grades"),
    ],
)
def test_pending_mixed_sources_disappear(mixed_scan, left, right, day, remaining):
    """两边日期相同也不能整项消失。曾有冲突时，只剩任意一方均不足以解除冲突。"""
    original = {left: 26, right: day}
    mixed_scan("written", **original)
    preview = {remaining: original[remaining]} if remaining else {}
    mixed_scan("skipped_incomplete", **preview)


@pytest.mark.parametrize(
    ("left", "right"), [("todo", "announcement"), ("todo", "grades"), ("announcement", "grades")]
)
def test_mixed_conflict_resolved_or_checked(mixed_scan, previous, left, right):
    """两边仍在时可重复同步、确认改期。用户勾选后允许撤下。"""
    conflict = {left: 26, right: 27}
    mixed_scan("written", **conflict)
    mixed_scan("unchanged", **conflict)
    resolved = {left: 27, right: 27}
    mixed_scan("written", **resolved)
    mixed_scan("unchanged", **resolved)
    text = previous.read_text(encoding="utf-8")
    assert "截止时间冲突" not in text and "- [ ] **2098-12-27" in text
    previous.write_text(text.replace("- [ ] **", "- [x] **"), encoding="utf-8")
    mixed_scan("written")
    assert "Assignment 1" not in previous.read_text(encoding="utf-8")


def test_mixed_conflict_rechecks_only_missing_page(recheck_scan, courses, monkeypatch):
    """同一条作业先后遇到主页、成绩页漏项，只复查当轮缺项的课程和页面。"""
    invoke, path, _ = recheck_scan
    course, other = courses
    todo = scraper.parse_due_entries(
        [{"title": "Assignment 1", "due_text": "Due 12/26/2098"}], course
    )
    grade = DeadlineEvidence("grades", date(2098, 12, 27), "Due 12/27/2098")

    def scan(missing=None):
        calls = {"todo": [], "grades": []}

        def read(source, c):
            calls[source].append(c)
            if c != course or (source == missing and calls[source].count(course) == 1):
                return []
            return todo if source == "todo" else [(course.code + "_Assignment 1", grade)]

        monkeypatch.setattr(scraper, "scrape_due_items", lambda p, c, console: read("todo", c))
        monkeypatch.setattr(
            service.deadlines, "read_grade_deadlines", lambda p, c: read("grades", c)
        )
        data, items = invoke([])
        for source, reads in calls.items():
            assert reads.count(course) == 1 + int(source == missing) and reads.count(other) == 1
        assert [r["page_retries"] for r in data["due_coverage"]] == [int(bool(missing)), 0]
        assert data["due_complete"] and data["date_conflicts"] == 1
        [item] = items
        assert set(item["sources"]) == {"todo", "grades"}
        return data["due_file_status"]

    assert scan() == "written"
    before = file_snapshot(path)
    for missing in ("todo", "grades", None):
        assert scan(missing) == "unchanged"
        assert file_snapshot(path) == before


def test_mixed_conflict_rechecks_announcement_before_writing(recheck_scan, courses, monkeypatch):
    """同课的另一条公告不能替代旧日期，也不能覆盖仍有冲突的公告原文。"""
    invoke, path, command = recheck_scan
    course = courses[0]
    grade = DeadlineEvidence("grades", date(2098, 12, 26), "Due 12/26/2098")
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: [("Assignment 1", grade)] if c == course else [],
    )
    old, other = _assignment_notice(course), _assignment_notice(course, 2)
    data, original = invoke([old])
    assert data["due_complete"] and data["date_conflicts"] == 1
    before = file_snapshot(path)
    raw = path.parent / course.slug / "announcements.md"
    saved = file_snapshot(raw) if command == "run" else None
    data, items = invoke([other], [other])
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert not data["due_coverage"][0]["announcement_ok"]
    assert {i["title"] for i in items} == {"Assignment 1", "Assignment 2"}
    assert file_snapshot(path) == before
    if command == "run":
        assert file_snapshot(raw) == saved

    data, items = invoke([], [old])
    assert data["due_complete"] and data["due_file_status"] == "unchanged"
    assert [r["announcement_rechecks"] for r in data["due_coverage"]] == [1, 0]
    assert items == original and file_snapshot(path) == before
    assert invoke([old])[0]["due_file_status"] == "unchanged"


def test_mixed_three_sources_guard_stays_at_write_time(tmp_path):
    """直接写入和预演都要核对旧文件，不能分散到不同任务或用同名记录抵扣。"""
    path = tmp_path / "due.md"
    notice = DeadlineEvidence("announcement", DAY, "Deadline 17:00", "17:00")
    grade = DeadlineEvidence("grades", DAY.replace(day=25), "Due Oct 25, 2026")
    task = resolve_deadline(OLD, notice, grade)
    assert task.date_conflict and write_due_markdown(path, COURSES, [task], today=DAY)
    before = file_snapshot(path)
    two = resolve_deadline(OLD, grade)
    for preview in (
        [two],
        [two, replace(task, course_id=SECOND.bb_id)],
        [two, replace(task, kind="exam")],
        [two, replace(ENTRY, sources=("announcement",), deadline_evidence=(notice,))],
        [resolve_deadline(OLD, replace(notice, time=""), grade)],
        [resolve_deadline(OLD, notice), replace(OLD, sources=("grades",))],
    ):
        for dry_run in (False, True):
            status = update_due_markdown(path, COURSES, preview, dry_run=dry_run, today=DAY)
            assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    revised = resolve_deadline(OLD, notice, replace(grade, day=DAY))
    assert write_due_markdown(path, COURSES, [revised], today=DAY)


def test_mixed_unique_migration_cannot_reuse_an_existing_content_id(tmp_path):
    path = tmp_path / "due.md"
    notice = DeadlineEvidence("announcement", DAY, "Deadline today")
    task = resolve_deadline(OLD, notice)
    other = replace(ENTRY, content_id="_12_1")
    rows = [task, ENTRY, other]
    assert write_due_markdown(path, COURSES, rows, today=DAY)
    assert update_due_markdown(path, COURSES, rows, today=DAY) == DueFileStatus.UNCHANGED
    _mark(path, 1)
    _mark(path, 2)
    before = file_snapshot(path)
    assert (
        update_due_markdown(path, COURSES, [ENTRY], today=DAY) == DueFileStatus.SKIPPED_INCOMPLETE
    )
    assert file_snapshot(path) == before
    new = replace(ENTRY, content_id="_13_1", title="HW #01", due_date=DAY.replace(day=27))
    assert write_due_markdown(path, COURSES, [new], today=DAY)


def test_mixed_todo_date_not_lent_by_grades(tmp_path):
    path = tmp_path / "due.md"
    grade = DeadlineEvidence("grades", DAY, "Due Oct 24, 2026")
    known = resolve_deadline(OLD, grade)
    tbd = scraper.parse_due_entries([{"title": OLD.title, "due_text": "Due TBD"}], FIRST)[0]
    borrowed = resolve_deadline(tbd, grade)
    assert write_due_markdown(path, COURSES, [known], today=DAY)
    assert (
        update_due_markdown(path, COURSES, [borrowed], today=DAY)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )
    # 若此前公告明确了日期，无法只靠成绩页抵扣。
    notice = DeadlineEvidence("announcement", DAY, "Deadline today")
    assert write_due_markdown(path, COURSES, [resolve_deadline(borrowed, notice)], today=DAY)
    assert (
        update_due_markdown(path, COURSES, [borrowed], today=DAY)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )
    # 上次原本就是待定，成绩页补出同一个日期，可以原样重跑。
    fresh = tmp_path / "new.md"
    assert write_due_markdown(fresh, COURSES, [borrowed], today=DAY)
    assert update_due_markdown(fresh, COURSES, [borrowed], today=DAY) == DueFileStatus.UNCHANGED


@pytest.mark.parametrize(
    ("todo", "postponed"), [(None, True), ("", False), ("", True), ("Due TBD", True)]
)
def test_mixed_originally_undated_sources_can_repeat(tmp_path, todo, postponed):
    """公告明确延期、To Do 原本没有日期时，成绩页唯一的日期不触发误拦。"""
    path = tmp_path / "due.md"
    tasks = (
        []
        if todo is None
        else scraper.parse_due_entries([{"title": "Assignment 1", "due_text": todo}], FIRST)
    )
    notices = (
        scraper.parse_announcement_due_items(
            [
                {
                    "title": "Assignment 1",
                    "body_markdown": "Assignment 1 deadline postponed until further notice.",
                }
            ],
            FIRST,
            today=DAY,
        )
        if postponed
        else []
    )
    grade = DeadlineEvidence("grades", DAY, "Due 10/24/2026 19:00", "19:00")
    rows = [("Assignment 1", grade)]
    items = merge_grade_deadlines(FIRST, merge_due_items(tasks, notices), rows)
    [item] = items
    assert item.due_date == DAY and item.due_time == "19:00"
    assert item.needs_review and ("announcement" in item.sources) == postponed
    assert write_due_markdown(path, COURSES, items, today=DAY)
    old = due.pending_todos(path)[FIRST.bb_id]
    assert not old.recheck_source("todo", tasks)
    assert not old.recheck_source("announcement", notices)
    assert not old.recheck_grades(FIRST, rows)
    assert update_due_markdown(path, COURSES, items, today=DAY) == DueFileStatus.UNCHANGED
    grade_only = merge_grade_deadlines(FIRST, [], rows)
    assert (
        update_due_markdown(path, COURSES, grade_only, today=DAY)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )


def test_mixed_clock_loss_and_valid_move_preserve_the_right_files(
    recheck_scan, courses, monkeypatch
):
    invoke, path, command = recheck_scan
    course = courses[0]

    def set_time(clock):
        rows = [{"title": "Assignment 1", "due_text": f"Due 12/27/2098{clock}"}]
        tasks = scraper.parse_due_entries(rows, course)
        monkeypatch.setattr(
            scraper, "scrape_due_items", lambda p, c, console: tasks if c == course else []
        )

    full = _assignment_notice(course, clock=" at 17:00")
    partial = _assignment_notice(course)
    another = _assignment_notice(course, 2)
    set_time("")
    assert invoke([full])[0]["due_complete"]
    raw = path.parent / course.slug / "announcements.md"
    saved = file_snapshot(raw) if command == "run" else None
    before = file_snapshot(path)
    data, _ = invoke([partial], [partial])
    assert not data["due_complete"] and file_snapshot(path) == before
    if command == "run":
        assert file_snapshot(raw) == saved
    assert invoke([partial], [full])[0]["due_file_status"] == "unchanged"
    # 同一作业改由 To Do 单独提供相同的精确日期，允许迁移，另一条公告正常写入。
    set_time(" 17:00")
    data, items = invoke([another], [another])
    assert data["due_complete"] and len(items) == 2
    if command == "run":
        assert another["title"] in raw.read_text(encoding="utf-8")


@pytest.mark.parametrize("retry", ["timeout", "lost_new_row"])
def test_mixed_grade_retry_preserves_first_preview(recheck_scan, courses, monkeypatch, retry):
    """首读只有新行，复查超时或只找回旧行时，保留首读预览和旧清单。"""
    invoke, path, _ = recheck_scan
    course = courses[0]
    notice = _assignment_notice(course, day=26)
    old = [["Assignment 1", "Due: December 27, 2098"]]
    new = [["Assignment 2", "Due: December 28, 2098 17:00"]]
    page = Mock()

    def visit(url, **kwargs):
        page.url = url
        if page.goto.call_count == 3 and retry == "timeout":
            raise TimeoutError("复查超时")
        page.evaluate.return_value = new if page.goto.call_count == 2 else old

    page.goto.side_effect = visit
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: read_grade_deadlines(page, c) if c == course else [],
    )
    data, _ = invoke([notice])
    assert data["due_complete"] and data["date_conflicts"] == 1 and page.goto.call_count == 1
    before = file_snapshot(path)
    data, items = invoke([notice])
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    row, other = data["due_coverage"]
    assert page.goto.call_count == 3 and row["page_retries"] == 1 and not other["page_retries"]
    assert not row["grades_ok"] and row["grade_dates"] == 1 and data["grades_failed"] == 1
    assert [(i["title"], i["sources"], i["due_date"], i["due_time"]) for i in items] == [
        ("Assignment 1", ["announcement"], "2098-12-26", None),
        ("Assignment 2", ["grades"], "2098-12-28", "17:00"),
    ]
    assert file_snapshot(path) == before


def test_mixed_protection_survives_adoption(mixed_scan):
    """纯 To Do 吸收公告后，下一轮仍须保护同一条旧任务。"""
    mixed_scan("written", todo=26)
    mixed_scan("written", todo=26, announcement=27)
    mixed_scan("skipped_incomplete")


# 项目阶段与交付物迁移

_PROJECT_DAY = date(2026, 12, 27)
_PROJECT_COURSE = Course("_1_1", "AAA1001")
STAMP = DeadlineEvidence(
    "announcement", _PROJECT_DAY, "Submit your final report by December 27, 2026."
)
_OLD_PROJECT = DueItem(
    _PROJECT_COURSE.bb_id,
    _PROJECT_COURSE.code,
    _PROJECT_COURSE.title,
    "Final Project · final report",
    _PROJECT_DAY,
    kind="assignment",
    sources=("announcement",),
    deadline_evidence=(STAMP,),
)


def _write(path, items):
    return due.update_due_markdown(path, [_PROJECT_COURSE], items, today=_PROJECT_DAY)


@pytest.mark.parametrize(
    ("old", "first", "second"),
    [
        (
            "Final Project · final report",
            "Final Project - Part 1 · final report",
            "Final Project - Part 2 · final report",
        ),
        ("Project 1", "Project 1 - Part A", "Project 1 - Part B"),
        (
            "Final Project - Part 1",
            "Final Project - Part 1 · final report",
            "Final Project - Part 1 · 视频提交",
        ),
    ],
)
@pytest.mark.parametrize("checked", [True, False])
def test_split_project_never_inherits_a_shared_checkbox(tmp_path, old, first, second, checked):
    path = tmp_path / "due.md"
    _write(path, [replace(_OLD_PROJECT, title=old)])
    if checked:
        path.write_text(
            path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **"), encoding="utf-8"
        )
    items = [replace(_OLD_PROJECT, title=t) for t in (first, second)]
    assert _write(path, items) == DueFileStatus.WRITTEN
    output = path.read_text(encoding="utf-8")
    assert output.count("- [ ] **") == 2 and "- [x] **" not in output
    assert ("旧勾选" in output) == checked
    assert all(t.needs_review == checked for t in items)
    before = file_snapshot(path)
    assert _write(path, items[::-1]) == DueFileStatus.UNCHANGED
    assert file_snapshot(path) == before
    assert _write(path, items[:1]) == DueFileStatus.SKIPPED_INCOMPLETE
    assert file_snapshot(path) == before


@pytest.mark.parametrize(
    "case",
    [
        "other-project",
        "other-text",
        "other-deliverable",
        "no-text",
        "already-counted",
        "other-source",
    ],
)
def test_renaming_cannot_hide_an_unrelated_loss(tmp_path, case):
    path = tmp_path / "due.md"
    newer = replace(_OLD_PROJECT, title="Final Project - Part 1 · final report")
    old = [_OLD_PROJECT]
    if case == "already-counted":
        old.append(newer)
    elif case == "other-project":
        newer = replace(newer, title="Course Project - Part 1 · final report")
    elif case == "other-text":
        newer = replace(
            newer, deadline_evidence=(replace(STAMP, text="Revised paper due December 27."),)
        )
    elif case == "other-deliverable":
        newer = replace(newer, title="Final Project - Part 1 · 视频提交")
    elif case == "no-text":
        old = [replace(_OLD_PROJECT, deadline_evidence=())]
    elif case == "other-source":
        newer = replace(
            newer, sources=("content",), deadline_evidence=(replace(STAMP, source="content"),)
        )
    _write(path, old)
    before = file_snapshot(path)
    assert _write(path, [newer]) == DueFileStatus.SKIPPED_INCOMPLETE
    assert file_snapshot(path) == before


@pytest.mark.parametrize(
    "stage, label",
    [
        ("Final Project Part I", "Final Project - Part 1"),
        ("Project 1 Part A", "Project 1 - Part A"),
    ],
)
def test_full_stage_only_matches_an_equivalent_label(stage, label):
    content = replace(
        _OLD_PROJECT, title=stage, content_id="_9_1", sources=("content",), deadline_evidence=()
    )
    report = replace(_OLD_PROJECT, title=label + " · final report")
    video = replace(_OLD_PROJECT, title=label + " · 视频提交")
    tasks = due.merge_due_items([], [report, video, replace(_OLD_PROJECT, title=label)], [content])
    assert len(tasks) == 3
    [joined] = [t for t in tasks if t.content_id]
    assert joined.title == stage and "announcement" in joined.sources
    stamp = replace(STAMP, source="grades")
    enriched = due.merge_grade_deadlines(_PROJECT_COURSE, tasks, [(label, stamp)])
    assert len(enriched) == 3
    assert all(("grades" in t.sources) == bool(t.content_id) for t in enriched)


@pytest.mark.parametrize("command", ["run", "due"])
@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize("case", ["unnamed", "stages"])
def test_update_legacy_notice_in_both_commands(
    case, checked, command, tmp_path, cli, courses, monkeypatch
):
    from bb_sync.blackboard import scraper

    course = courses[1]
    if case == "unnamed":
        body = "请于2026年12月27日前提交作业一和作业二。"
        old_name = "未命名提交 · " + body
        titles = ["作业通知"]
    else:
        body = STAMP.text
        old_name = _OLD_PROJECT.title
        titles = ["Final Project - Part 1", "Final Project - Part 2"]
    task = replace(
        _OLD_PROJECT,
        course_id=course.bb_id,
        course_code=course.code,
        course_title=course.title,
        title=old_name,
        deadline_evidence=(replace(STAMP, text=body),),
    )
    path = tmp_path / "due.md"
    assert due.write_due_markdown(path, courses, [task])
    if checked:
        path.write_text(
            path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **"), encoding="utf-8"
        )
    notices = [
        dict(posted_on="December 10, 2026", posted_to=course.title, title=t, body_markdown=body)
        for t in titles
    ]
    monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda page: notices)
    args = ["--json", command, "--root", str(tmp_path)]
    data = cli(args).json()
    assert data["due_complete"] and data["due_file_status"] == "written"
    assert all(not c["announcement_rechecks"] for c in data["due_coverage"])
    text = path.read_text(encoding="utf-8")
    assert text.count("- [ ] **") == 2 and "- [x] **" not in text
    assert ("旧勾选" in text) == checked
    before = file_snapshot(path)
    assert cli(args).json()["due_file_status"] == "unchanged"
    assert file_snapshot(path) == before


# 新增任务与连续同步


@pytest.fixture(params=["due", "run"])
def sync_after_check(request, cli, courses, monkeypatch, tmp_path, fixed_scan_day):
    """只替换 BB 返回的输入，保留解析、跨来源合并、读回勾选和清单写入。"""
    command = request.param
    course = courses[1]
    path = tmp_path / "due.md"

    def scan(notices, expected):
        raw = [
            {
                "posted_on": "November 25, 2026",
                "posted_to": course.title,
                "title": title,
                "body_markdown": body,
            }
            for title, body in notices
        ]
        monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda page: raw)
        result = cli(["--json", command, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        assert data["due_complete"] and not data["date_conflicts"]
        assert data["due_file_status"] == expected
        items = data["items" if command == "due" else "due_items"]
        assert all(i["course_id"] == course.bb_id and i["kind"] == "assignment" for i in items)
        return items

    def update(notice, *, content=None, previous=None):
        if content:
            title, body = content
            entry = ContentEntry(course.bb_id, "_20_1", title, body, "")

            def read(page, selected, **kwargs):
                return ContentScan(entries=[entry] if selected == course else [], pages=1)

            monkeypatch.setattr(service.content, "scan_content_tree", read)

        original = [previous] if previous else []
        [old] = scan(original, "written")
        text = path.read_text(encoding="utf-8")
        assert text.count("\n- [ ] **") == 1
        path.write_text(text.replace("\n- [ ] **", "\n- [x] **"), encoding="utf-8")

        # 新公告排在旧公告前，避免靠返回顺序继承第一个勾选。
        notices = [notice, *original]
        items = scan(notices, "written")
        updated = path.read_text(encoding="utf-8")
        [checked] = [line for line in updated.splitlines() if line.startswith("- [x] **")]
        assert old["title"] in checked and old["due_date"] in checked
        pending = [line for line in updated.splitlines() if line.startswith("- [ ] **")]
        assert len(pending) + 1 == len(items)

        stamp = path.stat().st_mtime_ns
        assert scan(notices, "unchanged") == items
        assert path.read_text(encoding="utf-8") == updated and path.stat().st_mtime_ns == stamp
        return items, checked, pending

    return update


_FIRST_DUE = "Submit under the assignment “Assignment 1” by December 26.\n"


@pytest.mark.parametrize(
    ("body", "label", "day", "clock"),
    [
        (_FIRST_DUE + "Assignment 2 is due December 26.", "Assignment 2", 26, None),
        (_FIRST_DUE + "Assignment 2 is due December 28 at 17:00.", "Assignment 2", 28, "17:00"),
        (_FIRST_DUE + "HW2 is due December 27.", "HW2", 27, None),
        ("Please submit Assignment 1 and Assignment 2 by December 26.", "Assignment 2", 26, None),
    ],
    ids=["same-day", "later", "short-name", "shared-deadline"],
)
def test_numbered_assignment_after_checked_content(sync_after_check, body, label, day, clock):
    items, checked, pending = sync_after_check(
        ("Homework Updates", body),
        content=("Assignment 1", "Please submit Assignment 1 by December 26, 2026."),
    )
    assert len(items) == 2
    [existing] = [i for i in items if i["content_id"] == "_20_1"]
    assert existing["due_date"] == "2026-12-26" and not existing["due_time"]
    assert set(existing["sources"]) == {"content", "announcement"}
    assert "Assignment 1" in checked
    [new] = [i for i in items if not i["content_id"]]
    assert new["sources"] == ["announcement"] and label in new["title"]
    assert (new["due_date"], new["due_time"]) == (f"2026-12-{day}", clock)
    assert any(label in e["text"] for e in new["deadline_evidence"])
    [row] = pending
    assert label in row and new["due_date"] in row


@pytest.mark.parametrize("day", [27, 28])
@pytest.mark.parametrize("delivery", ["final report", "project video"])
def test_same_deliverable_in_next_project_part(sync_after_check, delivery, day):
    def notice(part, deadline):
        return (
            f"Final Project - Part {part}",
            f"Submit your {delivery} by December {deadline}, 2026.",
        )

    items, checked, pending = sync_after_check(notice(2, day), previous=notice(1, 27))
    assert len(items) == 2
    [row] = pending
    assert "Part 1" in checked and "Part 2" in row
    for part, expected in [(1, 27), (2, day)]:
        [item] = [i for i in items if f"Part {part}" in i["title"]]
        assert item["due_date"] == f"2026-12-{expected}"
        assert item["sources"] == ["announcement"]
        assert {e["date"] for e in item["deadline_evidence"]} == {item["due_date"]}


@pytest.mark.parametrize("day", [27, 28])
def test_video_added_after_report_in_same_part(sync_after_check, day):
    title = "Final Project Part I"
    items, checked, pending = sync_after_check(
        (title, f"Please submit your introduction video by December {day}, 2026."),
        previous=(title, "Submit your final report by December 27, 2026."),
    )
    assert len(items) == 2
    [row] = pending
    assert "Part 1" in checked and "Part 1" in row
    assert "视频" in row or "video" in row.lower()
    assert f"2026-12-{day}" in row
    [video] = [i for i in items if any("video" in e["text"] for e in i["deadline_evidence"])]
    assert video["title"] in row and video["needs_review"]
    assert video["due_date"] == f"2026-12-{day}"


_REPORT = ("Project 1", "Submit your final report by December 27, 2026.")


@pytest.mark.parametrize(
    ("body", "day"),
    [
        ("Submit an introduction video by December 27, 2026.", 27),
        ("Please submit your introduction video by December 28, 2026.", 28),
        ("Please submit your video by December 27, 2026.", 27),
        ("请在2026年12月27日前上传项目视频。", 27),
    ],
    ids=["intro-same-day", "intro-later", "video", "chinese"],
)
def test_project_video_has_its_own_unchecked_row(sync_after_check, body, day):
    items, checked, pending = sync_after_check(("Project 1 Guidelines", body), content=_REPORT)
    assert len(items) == 2
    [report] = [i for i in items if i["content_id"] == "_20_1"]
    assert report["sources"] == ["content"] and report["due_date"] == "2026-12-27"
    assert "Project 1" in checked
    [video] = [i for i in items if i["sources"] == ["announcement"]]
    assert video["needs_review"] and not video["content_id"]
    assert video["due_date"] == f"2026-12-{day}"
    [row] = pending
    assert video["title"] in row and video["due_date"] in row
    assert "视频" in row or "video" in row.lower()


def test_explicit_destination_refers_to_existing_assignment(sync_after_check):
    notice = (
        "Project 1 Guidelines",
        "Submit your introduction video under the assignment “Project 1” by December 27, 2026.",
    )
    items, checked, pending = sync_after_check(notice, content=_REPORT)
    [item] = items
    assert item["content_id"] == "_20_1" and "Project 1" in checked and not pending
    assert set(item["sources"]) == {"content", "announcement"}
    assert any("introduction video" in e["text"] for e in item["deadline_evidence"])


@pytest.mark.parametrize("kind", ["migration", "missing", "recover", "checked", "same_day"])
def test_conflicting_announcements_require_each_deadline(recheck_scan, courses, monkeypatch, kind):
    """旧版两条公告可以归并，后续不能用同一条公告或其他来源抵掉未确认的日期。"""
    invoke, path, _ = recheck_scan
    a, b = courses
    first = _assignment_notice(a, day=26, clock=" at 16:00" if kind == "same_day" else "")
    last = dict(
        _assignment_notice(a, day=26 if kind == "same_day" else 27, clock=" at 17:00"),
        title="Assignment 1 updated deadline",
        body_markdown="Assignment 1 is due December "
        + ("26" if kind == "same_day" else "27")
        + ", 2098 at 17:00.",
    )
    entries = [first, last]
    if kind == "migration":
        # v2.8.3 的作业清单每个日期一行，没有独立来源摘录。
        old = [
            DueItem(
                a.bb_id, a.code, a.title, "Assignment 1", date(2098, 12, day), kind="assignment"
            )
            for day in (26, 27)
        ]
        assert write_due_markdown(path, courses, old)
        assert path.read_text(encoding="utf-8").count("【作业】Assignment 1") == 2
    else:
        data, items = invoke(entries)
        assert data["due_complete"] and len(items) == 1 and items[0]["date_conflict"]
    old_text = path.read_text(encoding="utf-8")
    if kind == "checked":
        old_text = old_text.replace("- [ ] **", "- [x] **")
    path.write_text(old_text + "\n保留笔记\n", encoding="utf-8")
    before = file_snapshot(path)
    monkeypatch.setattr(
        scraper,
        "scrape_due_items",
        lambda page, c, console: [sample_task(b, "HW 7")] if c == b else [],
    )
    snapshots = {
        "migration": [entries],
        "recover": [[last], list(reversed(entries))],
        "missing": [[last], [last, last]],
        "same_day": [[last], [last]],
        "checked": [[last]],
    }[kind]
    data, items = invoke(*snapshots)
    assert data["due_coverage"][0]["announcement_rechecks"] == len(snapshots) - 1
    if kind in {"missing", "same_day"}:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert before == file_snapshot(path)
        return
    assert data["due_complete"] and data["due_file_status"] == "written"
    text = path.read_text(encoding="utf-8")
    assert "HW 7" in text and "保留笔记" in text
    if kind != "checked":
        assert "公告 2098-12-26" in text and "公告 2098-12-27" in text
        again, _ = invoke(snapshots[-1])
        assert again["due_complete"] and again["due_file_status"] == "unchanged"


@pytest.mark.parametrize("selected", [26, 27])
@pytest.mark.parametrize("remaining", ["checked", "pending"])
def test_legacy_checked_date_cannot_cover_pending_notice(
    recheck_scan, courses, selected, remaining
):
    invoke, path, _ = recheck_scan
    course = courses[0]
    old = [
        DueItem(
            course.bb_id,
            course.code,
            course.title,
            "Assignment 1",
            date(2098, 12, d),
            kind="assignment",
        )
        for d in (26, 27)
    ]
    assert write_due_markdown(path, courses, old)
    stamp = f"**2098-12-{selected}"
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] " + stamp, "- [x] " + stamp),
        encoding="utf-8",
    )
    before = file_snapshot(path)
    entry = _assignment_notice(course, day=selected if remaining == "checked" else 53 - selected)
    if remaining == "checked":
        data, _ = invoke([entry], [entry])
        assert not data["due_complete"] and file_snapshot(path) == before
    else:
        data, _ = invoke([entry])
        assert data["due_complete"] and "- [ ] **" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("source", ["grades", "todo", "content"])
def test_merged_announcement_conflict_cannot_lose_dates(recheck_scan, courses, monkeypatch, source):
    invoke, path, _ = recheck_scan
    a = courses[0]
    first, last = (_assignment_notice(a, day=d) for d in (26, 27))
    if source == "grades":
        grade = DeadlineEvidence("grades", date(2098, 12, 27), "Due December 27, 2098")
        monkeypatch.setattr(
            service.deadlines,
            "read_grade_deadlines",
            lambda p, c: [("Assignment 1", grade)] if c == a else [],
        )
    if source == "todo":
        monkeypatch.setattr(
            scraper,
            "scrape_due_items",
            lambda p, c, console: (
                scraper.parse_due_entries(
                    [{"title": "Assignment 1", "due_text": "Due 12/27/2098"}], c
                )
                if c == a
                else []
            ),
        )
    if source == "content":
        task = replace(
            paper_entry(a),
            title="Assignment 1",
            body_text="Please submit a report by December 27, 2098.",
        )
        monkeypatch.setattr(
            service.content,
            "scan_content_tree",
            lambda p, c, **kw: ContentScan(entries=[task] if c == a else [], pages=1),
        )
    data, items = invoke([first, last])
    assert (
        data["due_complete"]
        and len(items) == 1
        and source in items[0]["sources"]
        and items[0]["date_conflict"]
    )
    before = file_snapshot(path)
    data, _ = invoke([last], [last])
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert before == file_snapshot(path)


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
