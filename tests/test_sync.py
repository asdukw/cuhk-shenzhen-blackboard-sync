"""同步流程中的公告分发、待办扫描和新增文件统计。"""

from __future__ import annotations

import contextlib
from pathlib import Path
from unittest.mock import Mock

import pytest
from playwright.sync_api import Page

from bb_sync.core import scan_courses, scan_home, scan_notices
from bb_sync.core.errors import NetworkError


@pytest.mark.parametrize("dry_run", [False, True])
def test_run_sync_integrates_due_markdown(monkeypatch, tmp_path: Path, dry_run: bool) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    class Dummy:
        browser = None
        request = None

        def close(self) -> None:
            pass

    class FakePlaywrightContext:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    monkeypatch.setattr(service.launcher, "ensure_browser", lambda *args, **kwargs: object())
    monkeypatch.setattr(
        service.launcher,
        "connect",
        lambda *args, **kwargs: contextlib.nullcontext((Dummy(), Dummy(), object())),
    )
    monkeypatch.setattr(service, "sync_playwright", lambda: FakePlaywrightContext())
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service, "sync_course", lambda *args, **kwargs: service.ContentScan(pages=1)
    )
    monkeypatch.setattr(service.scraper, "scrape_courses", lambda page, include, console: [course])
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [])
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

    class Dummy:
        browser = None
        request = None

        def close(self) -> None:
            pass

    class FakePlaywrightContext:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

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

    def fake_sync_course(
        page, course, course_dir, options, stats, downloads, announcements=None, *, on_home=None
    ):
        seen[course.bb_id] = [entry["title"] for entry in announcements or []]
        return service.ContentScan(pages=1)

    monkeypatch.setattr(service.launcher, "ensure_browser", lambda *args, **kwargs: object())
    monkeypatch.setattr(
        service.launcher,
        "connect",
        lambda *args, **kwargs: contextlib.nullcontext((Dummy(), Dummy(), object())),
    )
    monkeypatch.setattr(service, "sync_playwright", lambda: FakePlaywrightContext())
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "sync_course", fake_sync_course)
    monkeypatch.setattr(
        service.scraper, "scrape_courses", lambda page, include, console: [course_a, course_b]
    )
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [])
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
            raise NetworkError("主页超时")
        return [homework]

    def fake_parse(entries, course):
        if course is course_c:
            raise NetworkError("公告解析失败")
        return [quiz] if course is course_b else []

    announcements = {
        course_a.bb_id: [],
        course_b.bb_id: [{"quiz": "entry"}],
        course_c.bb_id: [],
    }
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [])
    monkeypatch.setattr(service.scraper, "scrape_due_items", fake_due)
    monkeypatch.setattr(service.scraper, "parse_announcement_due_items", fake_parse)

    console = Console(quiet=True)
    inputs = scan_courses.ScanInputs(scan_home.HomeTodos(console, {}), announcements)
    scan = scan_courses.scan_due_items(
        Mock(spec=Page),
        [course_a, course_b, course_c],
        console,
        inputs,
        content_scans={c.bb_id: service.ContentScan(pages=1) for c in (course_a, course_b)},
    )

    assert [item.title for item in scan.items] == ["Homework 1", "In-Class Quiz-1 (Oct.13)"]
    assert scan.todo_failed == 2
    assert scan.announcement_failed == 1
    assert scan.content_failed == 1
    assert scan.all_failed == 1
    assert scan.incomplete == 2


def test_scan_due_items_global_announcement_failure_marks_all_courses(monkeypatch) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    courses = [
        Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence"),
        Course(bb_id="_2_1", title="MDS5020:Data Mining_L01"),
    ]
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [])
    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda page, course, console: [])

    console = Console(quiet=True)
    scan = scan_courses.scan_due_items(
        Mock(spec=Page),
        courses,
        console,
        scan_courses.ScanInputs(scan_home.HomeTodos(console, {})),
        content_scans={c.bb_id: service.ContentScan(pages=1) for c in courses},
    )

    assert scan.todo_failed == 0
    assert scan.announcement_failed == len(courses)
    assert scan.all_failed == 0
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

    groups = scan_notices.load_announcements(
        Mock(spec=Page), [course_a, course_b], Console(quiet=True)
    )

    assert len(calls) == 1
    assert groups is not None
    assert [entry["title"] for entry in groups[course_a.bb_id]] == ["A"]
    assert groups[course_b.bb_id] == []


def test_load_announcements_failure_returns_none(monkeypatch) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    def fake_entries(page):
        raise NetworkError("公告超时")

    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", fake_entries)
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")

    assert scan_notices.load_announcements(Mock(spec=Page), [course], Console(quiet=True)) is None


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
        service.content,
        "scan_content_tree",
        lambda *args, **kwargs: service.ContentScan(files=[item], pages=1),
    )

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
        service.content,
        "scan_content_tree",
        lambda *args, **kwargs: service.ContentScan(files=[lecture, assignment], pages=1),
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
        service.content,
        "scan_content_tree",
        lambda *args, **kwargs: service.ContentScan(files=[item], pages=1),
    )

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
