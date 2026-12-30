"""项目阶段、交付物迁移及新增任务的独立勾选。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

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
from bb_sync.core import due, service
from conftest import file_snapshot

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
