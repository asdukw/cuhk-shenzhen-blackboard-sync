"""Blackboard To Do 日期、行去重与叶子条目提取。"""

from __future__ import annotations


def test_parse_due_date_supports_blackboard_formats() -> None:
    from datetime import date

    from bb_sync.blackboard.scraper import parse_due_date

    assert parse_due_date(" - Due 10/21/26") == date(2026, 10, 21)
    assert parse_due_date("Due 1/2/2027") == date(2027, 1, 2)
    assert parse_due_date("No date") is None
    assert parse_due_date("Due 13/40/26") is None


def test_parse_due_entries_normalizes_and_deduplicates() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_due_entries

    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {"title": "  Homework   1  ", "due_text": " - Due 10/10/26 "},
        {"title": "Homework 1", "due_text": "- Due 10/10/2026"},
        {"title": "", "due_text": "Due 10/11/26"},
    ]

    items = parse_due_entries(entries, course)

    assert len(items) == 1
    assert items[0].title == "Homework 1"
    assert items[0].course_code == "CSC5010"
    assert items[0].due_date is not None
    assert items[0].due_date.isoformat() == "2026-10-10"


def test_scrape_due_items_extracts_only_leaf_rows() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import scrape_due_items
    from bb_sync.core.output import Console

    class FakePage:
        def goto(self, url: str, **kwargs):
            assert "id=_18482_1" in url
            self.url = url
            return None

        def wait_for_selector(
            self, selector: str, timeout: int | None = None, state: str | None = None
        ) -> None:
            assert selector == "#pastDueView li, #dueView li"

        def wait_for_load_state(self, state: str | None = None, timeout: int | None = None) -> None:
            return None

        def wait_for_timeout(self, timeout: int) -> None:
            assert timeout <= 300

        def eval_on_selector_all(self, selector: str, script: str):
            assert selector == "#pastDueView, #dueView"
            assert "querySelector('.due')" in script
            return [
                {
                    "id": "pastDueView",
                    "busy": False,
                    "empty": True,
                    "counts": [],
                    "dates": 0,
                    "entries": [],
                },
                {
                    "id": "dueView",
                    "busy": False,
                    "empty": False,
                    "counts": [[1, 1]],
                    "dates": 1,
                    "entries": [{"title": "Homework 1", "due_text": "- Due 10/10/26"}],
                },
            ]

    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")
    items = scrape_due_items(FakePage(), course, Console(quiet=True))  # type: ignore[arg-type]

    assert [item.title for item in items] == ["Homework 1"]
