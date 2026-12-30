"""全局公告页面取样、课程归属和 Markdown 写入。"""

from __future__ import annotations

from pathlib import Path


def test_scrape_and_write_announcements_from_global_page(tmp_path: Path) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import scrape_announcement_entries, write_announcements
    from bb_sync.core.output import Console

    class FakePage:
        def goto(self, url: str, **kwargs):
            assert "viewChoice=3" in url
            assert "course_id=" not in url
            self.url = url
            return None

        def wait_for_selector(
            self, selector: str, timeout: int | None = None, state: str | None = None
        ) -> None:
            assert selector == "#announcementList > li"

        def wait_for_load_state(self, state: str | None = None, timeout: int | None = None) -> None:
            return None

        def wait_for_timeout(self, timeout: int) -> None:
            assert timeout <= 300

        def eval_on_selector_all(self, selector: str, script: str):
            assert selector == "#announcementList > li"
            assert "h3.item" in script
            assert ".vtbegenerated" in script
            assert "body_markdown" in script
            assert "toMarkdown" in script
            assert "posted_to" in script
            return [
                {
                    "title": "DDA5002 Tutorial 1 Recording",
                    "posted_on": "Posted on: Tuesday, September 15, 2026",
                    "body_markdown": (
                        "The recording is now available.\\n\\n"
                        "[Recording](https://example.com/recording)\\n\\n"
                        "![公告图片](https://example.com/qr.png)"
                    ),
                    "posted_by": "Posted by: Zhiqi\nPosted to: DDA5002:Optimization_L02",
                    "posted_to": "DDA5002:Optimization_L02",
                },
                {
                    "title": "Assignment 1 Released",
                    "posted_on": "Posted on: Monday, September 14, 2026",
                    "body_markdown": "Homework assignment 1 is now available.",
                    "posted_by": "Posted by: Junchi\nPosted to: DDA5002:Optimization_L02",
                    "posted_to": "DDA5002:Optimization_L02",
                },
            ]

    entries = scrape_announcement_entries(FakePage())  # type: ignore[arg-type]
    assert entries[0]["posted_to"] == "DDA5002:Optimization_L02"

    course = Course(bb_id="_18443_1", title="DDA5002:Optimization_L02")
    course_dir = tmp_path / "DDA5002_Optimization"
    count = write_announcements(
        course,
        course_dir,
        entries,
        False,
        Console(quiet=True),
    )

    markdown = (course_dir / "announcements.md").read_text(encoding="utf-8")
    assert count == 2
    assert "## DDA5002 Tutorial 1 Recording" in markdown
    assert "## Assignment 1 Released" in markdown
    assert "The recording is now available." in markdown
    assert "Homework assignment 1 is now available." in markdown
    assert "[Recording](https://example.com/recording)" in markdown
    assert "![公告图片](https://example.com/qr.png)" in markdown
    assert markdown.count("Posted by:") == 2
    assert "(无标题)" not in markdown


def test_group_announcement_entries_distributes_by_title_and_code() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import group_announcement_entries

    cross_listed = Course(
        bb_id="_18600_1", title="MDS5122:Deep Learning and Their Applications_L01"
    )
    dda = Course(bb_id="_18443_1", title="DDA5002:Optimization_L02")
    csc = Course(bb_id="_18482_1", title="CSC5010:Artificial Intelligence_L01 (2026-27 Term 1)")
    cec = Course(bb_id="_18514_1", title="CEC5010:Dialectics of Nature_L01L02L03")
    entries = [
        {
            "title": "DL",
            "posted_to": (
                "AIR5011/MDS5122:Deep Learning/Deep Learning and Their Applications "
                "(AY2026-27 Term1)"
            ),
        },
        {"title": "DDA", "posted_to": "DDA5002:Optimization_L02"},
        {"title": "CSC", "posted_to": "CSC5010:Artificial Intelligence_L01  (2026-27 Term 1)"},
        {
            "title": "DDA legacy",
            "posted_by": "Posted by: X\nPosted to: DDA5002:Optimization_L02",
        },
        {"title": "Institution", "posted_to": "Institution"},
    ]

    groups = group_announcement_entries(entries, [cross_listed, dda, csc, cec])

    assert [entry["title"] for entry in groups[cross_listed.bb_id]] == ["DL"]
    assert [entry["title"] for entry in groups[dda.bb_id]] == ["DDA", "DDA legacy"]
    assert [entry["title"] for entry in groups[csc.bb_id]] == ["CSC"]
    assert groups[cec.bb_id] == []


def test_group_announcement_entries_drops_ambiguous_course_code() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import group_announcement_entries

    section_a = Course(bb_id="_1_1", title="CSC5010:Artificial Intelligence_L01")
    section_b = Course(bb_id="_2_1", title="CSC5010:Artificial Intelligence_L02")
    entries = [{"title": "Ambiguous", "posted_to": "CSC5010:Artificial Intelligence"}]

    groups = group_announcement_entries(entries, [section_a, section_b])

    assert groups == {section_a.bb_id: [], section_b.bb_id: []}
