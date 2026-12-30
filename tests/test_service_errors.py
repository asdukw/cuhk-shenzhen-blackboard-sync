"""在真实 CLI 入口区分外部读取故障、浏览器断线和程序错误。"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as PWError

from bb_sync import cli as entry
from bb_sync.blackboard import columns, content, deadlines, downloader, scraper, status
from bb_sync.blackboard.models import ContentScan, FileItem
from bb_sync.core import content_tasks
from bb_sync.core.errors import AuthError, NetworkError
from conftest import file_snapshot


def _failure(monkeypatch, capsys, command: str, root: Path, code: int) -> str:
    args = ["bb-sync", "--json", command]
    if command != "status":
        args.extend(["--root", str(root)])
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exit_info:
        entry.main()
    assert exit_info.value.code == code
    streams = capsys.readouterr()
    assert streams.out == ""
    return streams.err


@pytest.mark.parametrize(
    ("module", "operation", "error"),
    [
        (content, "scan_content_tree", TypeError),
        (scraper, "scrape_announcement_entries", KeyError),
        (scraper, "parse_announcement_due_items", AttributeError),
        (content_tasks, "parse_content_tasks", ValueError),
        (scraper, "scrape_due_items", RuntimeError),
        (deadlines, "read_grade_deadlines", KeyError),
        (columns, "read_columns", TypeError),
        (deadlines, "read_detail_deadline", AttributeError),
        (status, "scrape_course_status", ValueError),
    ],
    ids=[
        "content",
        "notices",
        "notice-text",
        "body",
        "todos",
        "grades",
        "columns",
        "detail",
        "status",
    ],
)
def test_internal_errors_reach_main(
    monkeypatch, capsys, native_deadlines, previous, module, operation, error
):
    before = file_snapshot(previous)
    if module is deadlines:
        # 确保详情读取不会被评分列加速跳过。
        native_deadlines[0].side_effect = NetworkError("评分列不可用")
    stub = Mock(side_effect=error("内部测试异常"))
    monkeypatch.setattr(module, operation, stub)
    command = "status" if module is status else "due"
    stderr = _failure(monkeypatch, capsys, command, previous.parent, 1)
    assert stub.call_count == 1
    assert "未预期的错误" in stderr and error.__name__ in stderr
    assert file_snapshot(previous) == before


@pytest.mark.parametrize(
    ("error", "code"), [(AuthError("登录失效"), 3), (NetworkError("不可用"), 5)]
)
def test_status_external_failure_exit_code(courses, monkeypatch, capsys, tmp_path, error, code):
    read = Mock(side_effect=error)
    monkeypatch.setattr(status, "scrape_course_status", read)
    stderr = _failure(monkeypatch, capsys, "status", tmp_path, code)
    assert read.call_count == (1 if code == 3 else len(courses))
    assert "Traceback" not in stderr


def test_browser_disconnection_beats_page_fallback(monkeypatch, capsys, previous):
    closed = type("TargetClosedError", (PWError,), {"__module__": "playwright._impl._errors"})
    read = Mock(side_effect=closed("closed"))
    monkeypatch.setattr(scraper, "scrape_due_items", read)
    before = file_snapshot(previous)
    stderr = _failure(monkeypatch, capsys, "due", previous.parent, 7)
    assert "浏览器" in stderr and "Traceback" not in stderr
    assert read.call_count == 1
    assert file_snapshot(previous) == before


def test_all_sources_unavailable_exits_without_output(monkeypatch, capsys, previous):
    for module, name in [
        (content, "scan_content_tree"),
        (scraper, "scrape_due_items"),
        (scraper, "scrape_announcement_entries"),
    ]:
        monkeypatch.setattr(module, name, Mock(side_effect=NetworkError("未取得页面")))
    before = file_snapshot(previous)
    stderr = _failure(monkeypatch, capsys, "due", previous.parent, 5)
    assert "均抓取失败" in stderr
    assert file_snapshot(previous) == before


@pytest.mark.parametrize("internal", [False, True])
def test_only_external_download_failure_continues(
    cli, monkeypatch, capsys, previous, courses, internal
):
    files = [FileItem(f"文件{n}.pdf", f"https://bb/{n}", "lectures") for n in (1, 2)]

    def scan(page, course, **kwargs):
        return ContentScan(files=files if course == courses[0] else [], pages=1)

    monkeypatch.setattr(content, "scan_content_tree", scan)
    error = TypeError("内部测试异常") if internal else OSError("临时写入失败")
    download = Mock(side_effect=[error, ("exists", "文件2.pdf")])
    monkeypatch.setattr(downloader.DownloadSession, "download_item", download)
    if internal:
        before = file_snapshot(previous)
        assert "TypeError" in _failure(monkeypatch, capsys, "run", previous.parent, 1)
        assert download.call_count == 1
        assert file_snapshot(previous) == before
    else:
        result = cli(["--json", "run", "--root", str(previous.parent)])
        assert result.exit_code == 0, result.stderr
        assert result.json()["failed"] == 1
        assert [call.args[0] for call in download.call_args_list] == files
