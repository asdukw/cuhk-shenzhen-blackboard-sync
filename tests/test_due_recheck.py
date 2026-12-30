"""跨课程公告复查、历史时刻冲突和缺失证据的保护。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import ContentScan, DeadlineEvidence, DueItem
from bb_sync.core import service
from bb_sync.core.due import write_due_markdown
from conftest import file_snapshot, paper_entry, sample_task
from due_protection_helpers import _assignment_notice
from due_protection_helpers import recheck_scan as recheck_scan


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


def test_first_read_and_recheck_share_the_same_loader(recheck_scan, courses, monkeypatch):
    """全局公告复查仍走首读的入口，复查自身不再重试。"""
    from unittest.mock import Mock

    from bb_sync.core import scan_notices

    invoke, path, _ = recheck_scan
    notice = _assignment_notice(courses[0])
    assert invoke([notice])[0]["due_complete"]
    before = file_snapshot(path)
    load = Mock(wraps=scan_notices.load_announcements)
    monkeypatch.setattr(scan_notices, "load_announcements", load)
    data, _ = invoke([], [notice])
    assert data["due_complete"] and file_snapshot(path) == before
    assert [c.kwargs.get("recheck", False) for c in load.call_args_list] == [False, True]
