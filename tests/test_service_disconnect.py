"""同步、公告和提交状态查询中浏览器断线的传播。"""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

from bb_sync.core.errors import (
    NetworkError,
)
from browser_helpers import fake_target_closed as _fake_target_closed


def test_sync_course_propagates_target_closed_and_keeps_ordinary_failure(
    monkeypatch, tmp_path: Path
) -> None:
    from bb_sync.blackboard.models import Course, FileItem
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = FileItem("Tutorial 1", "https://bb/t1", "tutorials")
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda *args, **kwargs: service.ContentScan(files=[item], pages=1),
    )

    class _FakeDownloads:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def download_item(self, *args, **kwargs):
            raise self.exc

    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=False),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
    )
    error = _fake_target_closed()
    with pytest.raises(Exception) as got:
        service.sync_course(
            object(),
            course,
            tmp_path / "c1",
            options,
            service.SyncStats(),
            _FakeDownloads(error),  # type: ignore[arg-type]
            None,
        )
    assert got.value is error

    stats = service.SyncStats()
    service.sync_course(
        object(),
        course,
        tmp_path / "c2",
        options,
        stats,
        _FakeDownloads(OSError("network")),  # type: ignore[arg-type]
        None,
    )
    assert stats.failed == 1 and stats.downloaded == 0


def test_load_announcements_propagates_target_closed(monkeypatch) -> None:
    from bb_sync.core import service
    from bb_sync.core.output import Console

    error = _fake_target_closed()
    monkeypatch.setattr(
        service.scraper,
        "scrape_announcement_entries",
        lambda page: (_ for _ in ()).throw(error),
    )
    with pytest.raises(Exception) as got:
        service._load_announcements(object(), [], Console(quiet=True))
    assert got.value is error

    monkeypatch.setattr(
        service.scraper,
        "scrape_announcement_entries",
        lambda page: (_ for _ in ()).throw(NetworkError("announcements down")),
    )
    assert service._load_announcements(object(), [], Console(quiet=True)) is None


def test_scan_due_items_propagates_target_closed_from_todo_and_announcement(
    monkeypatch,
) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    console = Console(quiet=True)
    error = _fake_target_closed()
    monkeypatch.setattr(
        service.scraper, "scrape_due_items", lambda *args: (_ for _ in ()).throw(error)
    )
    with pytest.raises(Exception) as got:
        service._scan_due_items(object(), [course], console, content_scans={})
    assert got.value is error

    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda *args: [])
    monkeypatch.setattr(
        service.scraper,
        "parse_announcement_due_items",
        lambda *args: (_ for _ in ()).throw(error),
    )
    with pytest.raises(Exception) as got_ann:
        service._scan_due_items(
            object(),
            [course],
            console,
            {course.bb_id: []},
            content_scans={course.bb_id: service.ContentScan(pages=1)},
        )
    assert got_ann.value is error

    monkeypatch.setattr(
        service.scraper,
        "scrape_due_items",
        lambda *args: (_ for _ in ()).throw(NetworkError("todo down")),
    )
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *args: [])
    monkeypatch.setattr(service.scraper, "parse_announcement_due_items", lambda *args: [])
    scan = service._scan_due_items(
        object(),
        [course],
        console,
        {course.bb_id: []},
        content_scans={course.bb_id: service.ContentScan(pages=1)},
    )
    assert scan.todo_failed == 1 and scan.announcement_failed == 0


def test_collect_status_propagates_target_closed_and_keeps_ordinary_degradation(
    monkeypatch, tmp_path: Path
) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    course_a = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course_b = Course(bb_id="_2_1", title="DDA5002: Optimization")
    monkeypatch.setattr(
        service.launcher,
        "browser_session",
        lambda *args, **kwargs: contextlib.nullcontext(object()),
    )
    monkeypatch.setattr(service, "sync_playwright", lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(
        service.launcher,
        "connect",
        lambda *args, **kwargs: contextlib.nullcontext((object(), object(), object())),
    )
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service.scraper, "scrape_courses", lambda page, include, console: [course_a]
    )

    error = _fake_target_closed()
    monkeypatch.setattr(
        service.status_scraper,
        "scrape_course_status",
        lambda *args: (_ for _ in ()).throw(error),
    )
    with pytest.raises(Exception) as got:
        service.collect_status(service.StatusOptions(console=Console(quiet=True)))
    assert got.value is error

    monkeypatch.setattr(
        service.scraper, "scrape_courses", lambda page, include, console: [course_a, course_b]
    )
    calls: list[str] = []

    def fake_status(page, course, console):
        calls.append(course.bb_id)
        if course.bb_id == course_a.bb_id:
            raise NetworkError("ordinary page error")
        return []

    monkeypatch.setattr(service.status_scraper, "scrape_course_status", fake_status)
    stats = service.collect_status(service.StatusOptions(console=Console(quiet=True)))
    assert stats.failed == 1 and len(calls) == 2
