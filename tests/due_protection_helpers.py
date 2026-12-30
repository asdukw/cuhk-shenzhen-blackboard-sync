"""清单保护测试共用的课程、勾选操作、正文与公告复查夹具。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import ContentScan, Course, DueItem
from bb_sync.core import service
from conftest import paper_entry

FIRST = Course("_1_1", "TST1001 Fall 2026")
SECOND = Course("_2_1", "TST1001 Fall 2027")
COURSES = [FIRST, SECOND]
DAY = date(2026, 10, 24)
OLD = DueItem(FIRST.bb_id, FIRST.code, FIRST.title, "Assignment 1", DAY, sources=("todo",))
ENTRY = replace(OLD, content_id="_11_1", kind="assignment", sources=("content",))


def _mark(path: Path, index: int = 0, *, checked: bool = True) -> None:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    i = [i for i, s in enumerate(lines) if s.startswith("- [")][index]
    lines[i] = ("- [x]" if checked else "- [ ]") + lines[i][5:]
    path.write_text("".join(lines), encoding="utf-8")


def _checked(path: Path) -> list[str]:
    managed = path.read_text(encoding="utf-8").partition("<!-- bb-sync:end -->")[0]
    return [s for s in managed.splitlines() if s.startswith("- [x] **")]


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


def _progress_task(course, text):
    [task] = service.parse_content_tasks([replace(paper_entry(course), body_text=text)], course)
    return task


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
