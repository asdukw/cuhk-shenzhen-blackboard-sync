"""同步范围、失败预览、文件写入与跨学期课程目录归属。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import ContentScan, Course
from bb_sync.core import due, scan_notices, service
from bb_sync.core.errors import BbSyncError, NetworkError
from conftest import file_snapshot, raise_timeout, sample_task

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
        # 实际调用会传 changes 参数，必须保证触发的是来源异常。
        parse = Mock(side_effect=NetworkError("公告内容不完整"))
        monkeypatch.setattr(service.scraper, "parse_announcement_due_items", parse)
    if failure == "missing_key":
        monkeypatch.setattr(scan_notices, "load_announcements", lambda *a, **kw: {"_1_1": []})

    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    assert file_snapshot(previous) == before
    assert "未写入" in result.stderr and "新作业" in result.stderr
    assert "内容未变" not in result.stderr and "Congratulations" not in result.stderr
    payload = result.json()
    if failure == "parse":
        assert all(
            row["announcement_error"] == "公告解析失败（NetworkError）"
            for row in payload["due_coverage"]
        )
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


# 跨学期课程的目录归属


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
