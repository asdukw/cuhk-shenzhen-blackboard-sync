"""核对 Content 目录、附件、公告页与 To Do 的遍历、分批加载、重试和缺项保护。"""

from __future__ import annotations

import subprocess
import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from itertools import chain, cycle, repeat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard import scraper, todos
from bb_sync.blackboard.content import scan_content_tree
from bb_sync.blackboard.models import (
    BASE,
    PORTAL_COURSES,
    PORTAL_HOME,
    ContentEntry,
    ContentScan,
    Course,
    DueFileStatus,
    DueItem,
)
from bb_sync.blackboard.retry import PageReader, TransientReadError, is_transient, read_coverage
from bb_sync.blackboard.scraper import scrape_announcement_entries, scrape_due_items
from bb_sync.core import due, scan_home, service
from bb_sync.core.config import DEFAULT_KEYWORDS
from bb_sync.core.errors import AuthError, NetworkError
from bb_sync.core.output import Console
from conftest import file_snapshot, paper_entry, raise_timeout

# 目录遍历、附件与提交入口

_COURSE = Course("_1_1", "TST1001")
_HOME = f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id=_1_1"
_ROOT = f"{BASE}/webapps/blackboard/content/listContent.jsp?course_id=_1_1&content_id=_2_1"
_CHILD = _ROOT.replace("_2_1", "_3_1")
_FILE = f"{BASE}/bbcswebdav/pid-1-dt-content-rid-2_1/xid-2_1"
_PAPER = {
    "id": "contentListItem:_4_1",
    "title": "期末论文提交入口",
    "icon_alt": "Veriguide Assignment",
    "href": f"{BASE}/webapps/blackboard/content/contentWrapper.jsp?content_id=_4_1&extra=ignore",
    "body_text": "交电子版\n参考主题一\n参考主题二",
}


@pytest.mark.parametrize("content_first", [True, False])
def test_content_scraper_import_order(content_first: bool) -> None:
    """两个入口都可以独立先导入，读取目录和状态时不加载抓取门面。"""
    src = Path(__file__).resolve().parents[1] / "src"
    code = """
import sys
sys.path.insert(0, sys.argv[1])
if sys.argv[2] == "True":
    from bb_sync.blackboard import content, deadlines, downloader, status
    assert "bb_sync.blackboard.scraper" not in sys.modules
    from bb_sync.blackboard import scraper
else:
    from bb_sync.blackboard import scraper, content
from bb_sync.blackboard import announcement_tasks, announcements, portal, todos
assert scraper.IncompleteDueError is todos.IncompleteDueError
assert scraper.scrape_due_items is todos.scrape_due_items
assert scraper.scrape_courses is portal.scrape_courses
assert scraper.scrape_announcement_entries is announcements.scrape_announcement_entries
assert scraper.parse_announcement_due_items is announcement_tasks.parse_announcement_due_items
assert scraper.find_files is content.find_files
assert scraper.collect_menu_links is content.collect_menu_links
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(src), str(content_first)],
        check=True,
        timeout=30,
    )


def _visiting_page():
    page = Mock()
    page.visits = []

    def goto(url, **kwargs):
        page.visits.append(url)
        page.url = url
        return SimpleNamespace(status=200)

    page.goto.side_effect = goto
    return page


def _page(snapshot=None, folders=()):
    page = _visiting_page()

    def links(selector, expression):
        if "bbcswebdav" in selector:
            return [[_FILE, "Week:1.pdf"]] if page.url == _CHILD else []
        assert selector.startswith("#content_listContainer ")
        return list(folders) if page.url == _ROOT else [(_ROOT, "返回")]

    def evaluate(expression, *args):
        if page.url == _HOME:
            return [(_ROOT + "&mode=reset", "Assignments")]
        if page.url == _CHILD:
            return {"entries": [], "empty": True, "busy": False, "folders": [(_ROOT, "返回")]}
        if snapshot is not None:
            return {"folders": list(folders), **snapshot}
        return {"entries": [_PAPER], "empty": False, "busy": False, "folders": list(folders)}

    page.evaluate.side_effect = evaluate
    page.eval_on_selector_all.side_effect = links
    return page


def _scan(page, *, files=False, depth=3):
    return scan_content_tree(
        page, _COURSE, max_depth=depth, keywords=DEFAULT_KEYWORDS, collect_files=files
    )


def test_content_keeps_one_entry_and_never_follows_submission_or_other_courses():
    page = _page(
        folders=[
            (_CHILD.replace("_1_1", "_7_1"), "其他课程"),
            (_CHILD.replace(BASE, "https://example.org"), "外链"),
            (_PAPER["href"], "提交入口"),
            (_CHILD, "Week 1"),
            (_CHILD + "&mode=reset", "重复链接"),
        ]
    )
    result = _scan(page)
    assert page.visits == [_HOME, _ROOT, _CHILD]
    assert not result.errors and result.pages == 2
    assert not result.files
    assert all(
        "bbcswebdav" not in call.args[0] for call in page.eval_on_selector_all.call_args_list
    )
    (entry,) = result.entries
    assert (entry.course_id, entry.content_id) == ("_1_1", "_4_1")
    assert entry.icon_alt == "Veriguide Assignment" and entry.body_text == _PAPER["body_text"]
    assert entry.href.endswith("/contentWrapper.jsp") and entry.source_url == _ROOT


def test_content_and_download_share_folder_traversal():
    page = _page(folders=[(_CHILD, "Week 1")])
    result = _scan(page, files=True)
    assert page.visits == [_HOME, _ROOT, _CHILD]
    assert not result.errors and len(result.entries) == 1
    (item,) = result.files
    assert (item.name, item.url) == ("Week_1.pdf", _FILE)
    assert item.category == "assignments" and item.folder_hint == "Assignments / Week 1"


@pytest.mark.parametrize("depth", [1, 3])
def test_redraw_after_stable_snapshot_cannot_hide_subfolder(depth):
    child = dict(_PAPER, id="contentListItem:_3_1", title="Week 1", href=_CHILD, icon_alt="")
    page = _page({"entries": [child], "empty": False, "busy": False}, [(_CHILD, "Week 1")])
    # 两帧中都有子目录，但此后再查 DOM 已经没有链接。
    page.eval_on_selector_all.side_effect = lambda *_: []
    result = _scan(page, depth=depth)
    if depth == 1:
        assert page.visits == [_HOME, _ROOT]
        assert result.errors == ["达到 max_depth=1，还有 1 个目录未扫描"]
    else:
        assert page.visits == [_HOME, _ROOT, _CHILD]
        assert result.pages == 2 and not result.errors
    page.eval_on_selector_all.assert_not_called()


def test_inline_subfolder_links_must_settle_even_if_entry_text_is_unchanged():
    page = _page()
    evaluate = page.evaluate.side_effect
    reads = 0

    def delayed(script, *args):
        nonlocal reads
        snapshot = evaluate(script, *args)
        if page.url == _ROOT:
            reads += 1
            if reads >= 2:
                snapshot["folders"] = [(_CHILD, "补充材料")]
        return snapshot

    page.evaluate.side_effect = delayed
    result = _scan(page)
    assert reads == 3 and not result.retries and not result.errors
    assert page.visits == [_HOME, _ROOT, _CHILD]


@pytest.mark.parametrize(
    "snapshot, expected",
    [
        ({"entries": [], "empty": True, "busy": False}, True),
        ({"entries": [], "empty": True, "busy": True}, False),
        ({"entries": [], "empty": False, "busy": False}, False),
        ({"entries": [_PAPER], "empty": True, "busy": False}, False),
        ({"entries": [dict(_PAPER, id="")], "empty": False, "busy": False}, False),
        ({"entries": [dict(_PAPER, title="")], "empty": False, "busy": False}, False),
    ],
)
def test_content_distinguishes_verified_empty_from_unreadable(snapshot, expected):
    result = _scan(_page(snapshot))
    assert (not result.errors) == expected
    assert not result.entries


@pytest.mark.parametrize("first", ["welcome", "empty", "body"])
def test_late_paper_after_network_timeout_is_kept_without_reloading(first):
    page = _page()
    page.wait_for_load_state.side_effect = PWTimeout("网络仍有请求")
    evaluate = page.evaluate.side_effect
    welcome = dict(_PAPER, id="contentListItem:_9_1", title="Welcome", icon_alt="", href="")
    reads = 0

    def delayed(script, *args):
        nonlocal reads
        if page.url != _ROOT:
            return evaluate(script, *args)
        reads += 1
        rows = [welcome, _PAPER]
        if reads <= 2:
            if first == "body":
                rows = [welcome, dict(_PAPER, body_text="")]
            else:
                rows = [welcome] if first == "welcome" else []
        return {"entries": rows, "empty": not rows, "busy": False, "folders": []}

    page.evaluate.side_effect = delayed
    result = _scan(page)
    assert not result.errors and not result.retries
    assert page.visits == [_HOME, _ROOT]
    assert [entry.content_id for entry in result.entries] == ["_9_1", "_4_1"]
    assert result.entries[-1].body_text == _PAPER["body_text"]


def test_menu_checks_for_a_second_folder_even_after_network_idle():
    page = _page()
    evaluate = page.evaluate.side_effect
    menus = iter([[_ROOT], [_ROOT, _CHILD], [_ROOT, _CHILD]])

    def delayed(script, *args):
        if page.url == _HOME:
            return [(url, "课程资料") for url in next(menus)]
        return evaluate(script, *args)

    page.evaluate.side_effect = delayed
    result = _scan(page, files=True)
    assert page.visits == [_HOME, _ROOT, _CHILD]
    assert not result.errors and not result.retries
    assert [f.url for f in result.files] == [_FILE]


@pytest.mark.parametrize("url", [_HOME, _ROOT])
def test_unstable_views_exhaust_only_the_affected_page(url):
    page = _page()
    evaluate = page.evaluate.side_effect
    reads = 0

    def changing(script, *args):
        nonlocal reads
        if page.url != url:
            return evaluate(script, *args)
        reads += 1
        if url == _HOME:
            return [(_ROOT if reads % 2 else _CHILD, "课程资料")]
        return dict(evaluate(script, *args), entries=[dict(_PAPER, body_text=str(reads))])

    page.evaluate.side_effect = changing
    result = _scan(page)
    assert result.errors and not result.entries
    assert result.retries == 1 and page.visits.count(url) == 2
    assert reads == 2 * 12  # 初读与一次局部重试都必须耗尽各自的取样预算


def test_truncated_depth_and_child_timeout_preserve_preview():
    page = _page(folders=[(_CHILD, "Week 1")])
    result = _scan(page, depth=1)
    assert "max_depth" in result.errors[0] and len(result.entries) == 1
    assert page.visits == [_HOME, _ROOT]

    original = page.goto.side_effect

    def fail_child(url, **kwargs):
        if url == _CHILD:
            raise PWTimeout("不要把网络请求参数写进错误提示")
        return original(url, **kwargs)

    page.goto.side_effect = fail_child
    result = _scan(page)
    assert result.errors == ["Assignments / Week 1 加载超时"]
    assert len(result.entries) == 1


def test_unreadable_menu_or_login_redirect_blocks_overwrite():
    page = _page()
    page.goto.side_effect = lambda *a, **kw: SimpleNamespace(status=503)
    assert "HTTP 503" in _scan(page).errors[0]
    page = _page()
    page.evaluate.side_effect = lambda *a: None
    assert _scan(page).errors
    page = _page()
    page.goto.side_effect = None
    page.goto.return_value = SimpleNamespace(status=200)
    page.url = BASE + "/webapps/login/"
    assert "登录" in _scan(page).errors[0]


def test_content_scan_propagates_browser_disconnect():
    page = _page()
    closed = type("TargetClosedError", (Exception,), {"__module__": "playwright._impl._errors"})
    page.goto.side_effect = closed()
    with pytest.raises(closed):
        _scan(page)


def test_bad_directory_does_not_block_other_content_or_available_downloads():
    page = _page()
    bad = _ROOT.replace("_2_1", "_9_1")
    original = page.goto.side_effect
    evaluate = page.evaluate.side_effect

    def menu(expression, *args):
        if page.url == _HOME:
            return [(bad, "旧目录"), (_ROOT.replace("_2_1", "bad"), "失效"), (_ROOT, "资料")]
        return evaluate(expression, *args)

    def goto(url, **kwargs):
        response = original(url, **kwargs)
        if url == bad:
            response.status = 404
        return response

    page.evaluate.side_effect = menu
    page.goto.side_effect = goto
    page.eval_on_selector_all.side_effect = lambda selector, _script: (
        [
            (_FILE, "HW2.pdf"),
            (BASE + "/webapps/blackboard/bbcswebdav/t1", "Tutorial 1.pdf"),
            (BASE + "/bbcswebdav", "Notes.pdf"),
            ("https://example.org/bbcswebdav/", "外链"),
        ]
        if "bbcswebdav" in selector
        else []
    )
    result = _scan(page, files=True)
    assert page.visits == [_HOME, bad, _ROOT]
    assert any("HTTP 404" in reason for reason in result.errors)
    assert any("目录 ID" in reason for reason in result.errors)
    assert len(result.entries) == 1
    assert [(file.name, file.category) for file in result.files] == [
        ("HW2.pdf", "assignments"),
        ("Tutorial 1.pdf", "tutorials"),
        ("Notes.pdf", "lectures"),
    ]


def test_body_failure_does_not_discard_attachment_traversal():
    page = _page(folders=[(_CHILD, "Week 1")])
    evaluate = page.evaluate.side_effect

    def unreadable(expression, *args):
        if page.url == _ROOT:
            raise PWError("页面异常")
        return evaluate(expression, *args)

    page.evaluate.side_effect = unreadable
    result = _scan(page, files=True)
    assert result.errors and [f.url for f in result.files] == [_FILE]


@pytest.mark.parametrize("source", ["home", "observer", "body"])
def test_content_scan_propagates_internal_errors(source):
    page = _page()
    evaluate = page.evaluate.side_effect
    error = TypeError("内部逻辑故障")

    def on_home(p, course, observe):
        if source == "home":
            raise error
        observe()
        return True, None

    def read(script, *args):
        if page.url == (_ROOT if source == "body" else _HOME):
            raise error
        return evaluate(script, *args)

    page.evaluate.side_effect = read
    with pytest.raises(TypeError) as caught:
        scan_content_tree(
            page, _COURSE, max_depth=2, keywords={}, collect_files=False, on_home=on_home
        )
    assert caught.value is error


@pytest.mark.parametrize("malformed", [{"entries": [None]}, {"folders": [[_CHILD]]}])
def test_content_scan_rejects_malformed_snapshot(malformed):
    snapshot = {"busy": False, "empty": False, "entries": [_PAPER], **malformed}
    result = _scan(_page(snapshot))
    assert not result.entries and "格式异常" in result.errors[0]


def test_shared_menu_cannot_leave_the_directory_while_waiting():
    page = _page()
    original = page.goto.side_effect

    def redirect(url, **kwargs):
        response = original(url, **kwargs)
        page.url = _ROOT
        return response

    def moved(*args):
        page.url = _ROOT.replace("listContent.jsp", "contentWrapper.jsp")
        return [(_CHILD, "Week 1")]

    page.goto.side_effect = redirect
    page.evaluate.side_effect = moved
    home = scan_home.HomeTodos(Console(quiet=True), {})
    result = scan_content_tree(
        page, _COURSE, max_depth=3, keywords={}, collect_files=True, on_home=home.read
    )
    assert result.errors and page.visits == [_HOME]
    assert not result.entries and not result.files


@pytest.mark.parametrize(
    "target",
    [
        _ROOT,
        _ROOT.replace("_1_1", "_8_1"),
        _ROOT.replace(BASE, "https://example.org"),
        _ROOT.replace("course_id=_1_1&", ""),
        _ROOT + "&course_id=_1_1",
        _ROOT.replace("_2_1", "bad"),
        _ROOT + "&content_id=_3_1",
        _ROOT.replace("listContent.jsp", "contentWrapper.jsp"),
    ],
)
def test_shared_home_accepts_only_a_valid_same_course_directory(target):
    page = _page(folders=[(_CHILD, "Week 1")])
    original = page.goto.side_effect
    evaluate = page.evaluate.side_effect

    def redirect(url, **kwargs):
        response = original(url, **kwargs)
        if url == _HOME:
            page.url = target
        return response

    def read(script, *args):
        if page.visits[-1] == _HOME:
            return [(_ROOT, "Content")]
        return evaluate(script, *args)

    page.goto.side_effect = redirect
    page.evaluate.side_effect = read
    home = scan_home.HomeTodos(Console(quiet=True), {})
    result = scan_content_tree(
        page, _COURSE, max_depth=3, keywords={}, collect_files=True, on_home=home.read
    )
    if target == _ROOT:
        assert not result.errors and page.visits == [_HOME, _ROOT, _CHILD]
        assert [item.url for item in result.files] == [_FILE]
        items, error, retries = home.results[_COURSE.bb_id]
        assert error and not items and not retries
    else:
        assert result.errors and page.visits == [_HOME]
        assert not result.entries and not result.files
        page.eval_on_selector_all.assert_not_called()


@pytest.mark.parametrize("target", [_CHILD, _ROOT.replace("_1_1", "_8_1")])
def test_redirect_to_different_course_or_folder_is_not_empty(target):
    page = _page()
    original = page.goto.side_effect

    def redirect(url, **kwargs):
        response = original(url, **kwargs)
        if url == _ROOT:
            page.url = target
        return response

    page.goto.side_effect = redirect
    result = _scan(page)
    assert "跳转" in result.errors[0] and not result.entries


# 局部重试与永久错误

_SUBFOLDER = _ROOT.replace("_2_1", "_4_1")
_MENU = [(_ROOT, "作业"), (_CHILD, "课件")]
_ROW = {"id": "contentListItem:_5_1", "title": "报告", "icon_alt": "", "href": "", "body_text": ""}
_RETRY_PAPER = dict(_ROW, id="contentListItem:_6_1", body_text="提交截止时间")
_FOLDER = {
    "entries": [_ROW, _RETRY_PAPER],
    "empty": False,
    "busy": False,
    "folders": [(_SUBFOLDER, "补充")],
}


def _retry_page():
    page = _visiting_page()

    def evaluate(script, *args):
        if page.url == _HOME:
            return _MENU
        entries = [_ROW] if page.url == _ROOT else []
        return {"busy": False, "empty": not entries, "entries": entries, "folders": []}

    page.evaluate.side_effect = evaluate
    page.eval_on_selector_all.return_value = []
    return page


def _frames(page, url, *sequence, on_retry=None):
    """只替换指定页面的快照，序列结束后持续返回最后一帧。"""
    evaluate = page.evaluate.side_effect
    frames = iter(sequence)

    def snapshot(script, *args):
        if page.url != url:
            return evaluate(script, *args)
        if on_retry is not None and page.visits.count(url) > 1:
            return on_retry
        return next(frames, sequence[-1])

    page.evaluate.side_effect = snapshot


@pytest.mark.parametrize(
    "failure", [408, 500, 502, 503, 504, PWTimeout("超时"), PWError("net::ERR_CONNECTION_RESET")]
)
def test_transient_retry_only_failed_folder(failure):
    page = _retry_page()
    goto = page.goto.side_effect

    def once(url, **kwargs):
        response = goto(url, **kwargs)
        if url == _CHILD and page.visits.count(url) == 1:
            if isinstance(failure, Exception):
                raise failure
            response.status = failure
        return response

    page.goto.side_effect = once
    scan = _scan(page)
    assert page.visits == [_HOME, _ROOT, _CHILD, _CHILD]
    assert scan.retries == 1 and scan.pages == 2 and not scan.errors
    assert len(scan.entries) == 1


def test_unready_menu_and_busy_folder_retry_independently():
    page = _retry_page()
    evaluate = page.evaluate.side_effect

    def busy(script, *args):
        if page.visits.count(page.url) == 1:
            if page.url == _HOME:
                return None
            if page.url == _ROOT:
                return dict(evaluate(script, *args), busy=True)
        return evaluate(script, *args)

    page.evaluate.side_effect = busy
    scan = _scan(page)
    assert page.visits == [_HOME, _HOME, _ROOT, _ROOT, _CHILD]
    assert scan.retries == 2 and scan.pages == 2 and not scan.errors
    assert len(scan.entries) == 1


@pytest.mark.parametrize("recover", [True, False])
def test_late_failure_never_merges_partial_attempts(recover):
    page = _retry_page()
    evaluate = page.evaluate.side_effect

    def snapshot(script, *args):
        result = evaluate(script, *args)
        if page.url == _ROOT:
            label = "未加载完" if page.visits.count(_ROOT) == 1 else "补充"
            result["folders"] = [(_SUBFOLDER, label), (_SUBFOLDER, "重复")]
        return result

    def links(selector, script):
        if page.url != _ROOT:
            return []
        n = page.visits.count(_ROOT)
        assert "bbcswebdav" in selector
        if n == 1 or not recover:
            raise PWTimeout("secret")
        return [[f"{BASE}/bbcswebdav/file{n}", f"file{n}.pdf"]]

    page.evaluate.side_effect = snapshot
    page.eval_on_selector_all.side_effect = links
    scan = _scan(page, files=True)
    assert page.visits == [_HOME, _ROOT, _ROOT, _CHILD] + ([_SUBFOLDER] if recover else [])
    assert scan.retries == 1
    if recover:
        assert scan.pages == 3 and not scan.errors
        assert [f.name for f in scan.files] == ["file2.pdf"]
        assert len(scan.entries) == 1
    else:
        assert scan.pages == 1 and scan.errors == ["作业 加载超时"]
        assert not scan.files and not scan.entries


def test_child_replaced_after_attachment_timeout_is_incomplete():
    page = _retry_page()
    old = _SUBFOLDER.replace("_4_1", "_9_1")
    _frames(page, _ROOT, dict(_FOLDER, folders=[(old, "补充")]), on_retry=_FOLDER)

    def links(selector, script):
        if page.url != _ROOT:
            return []
        if page.visits.count(_ROOT) == 1:
            raise PWTimeout("超时")
        if "bbcswebdav" in selector:
            return [(f"{BASE}/bbcswebdav/file", "课件.pdf")]
        return [(_SUBFOLDER, "补充")]

    page.eval_on_selector_all.side_effect = links
    scan = _scan(page, files=True)
    assert page.visits == [_HOME, _ROOT, _ROOT, _CHILD, _SUBFOLDER]
    assert scan.retries == 1 and scan.errors and not scan.entries
    assert [f.name for f in scan.files] == ["课件.pdf"]


@pytest.mark.parametrize(
    "first, later",
    [
        (_MENU, _MENU[:1]),
        (_MENU, [_MENU[0], (_SUBFOLDER, "课件")]),
        ([*_MENU, (_CHILD + "&mode=reset", "重复")], _MENU),
        ({"busy": True, "folders": _MENU}, _MENU[:1]),
    ],
)
def test_menu_missing_a_folder_does_not_settle_across_retry(first, later):
    page = _retry_page()
    _frames(page, _HOME, first, later)
    scan = _scan(page)
    assert page.visits == [_HOME, _HOME]
    assert scan.retries == 1 and scan.errors and not scan.pages


def test_menu_recovers_on_retry_ignoring_labels_parameters_and_other_courses():
    page = _retry_page()
    first = [
        (_ROOT + "&mode=reset", "原名称"),
        _MENU[1],
        (_SUBFOLDER.replace("_1_1", "_9_1"), "外课"),
    ]
    _frames(page, _HOME, first, _MENU[:1], on_retry=_MENU)
    scan = _scan(page)
    assert page.visits == [_HOME, _HOME, _ROOT, _CHILD]
    assert scan.retries == 1 and not scan.errors
    assert [entry.folder for entry in scan.entries] == ["作业"]


@pytest.mark.parametrize(
    "later",
    [
        dict(_FOLDER, entries=[_ROW]),
        dict(_FOLDER, entries=[_ROW, dict(_RETRY_PAPER, id="contentListItem:_7_1")]),
        dict(_FOLDER, entries=[], empty=True),
        dict(_FOLDER, entries=[_ROW, dict(_RETRY_PAPER, body_text="")]),
        dict(_FOLDER, entries=[dict(_ROW, body_text="新正文"), dict(_RETRY_PAPER, body_text="")]),
        dict(_FOLDER, folders=[]),
    ],
    ids=["missing", "replaced", "empty", "blank_body", "swapped_body", "missing_folder"],
)
def test_folder_lost_content_never_settles_across_retry(later):
    page = _retry_page()
    _frames(page, _ROOT, _FOLDER, later)
    scan = _scan(page)
    assert page.visits == [_HOME, _ROOT, _ROOT, _CHILD]
    assert scan.retries == 1 and scan.errors and not scan.entries


def test_even_a_partial_frame_can_reveal_another_entry():
    page = _retry_page()
    third = dict(_RETRY_PAPER, id="contentListItem:_7_1")
    # A+B、A+C、再稳定于 A+B，不能忽略只在中间出现过的 C。
    _frames(page, _ROOT, _FOLDER, dict(_FOLDER, entries=[_ROW, third]), _FOLDER)
    scan = _scan(page)
    assert scan.retries == 1 and scan.errors and not scan.entries


@pytest.mark.parametrize("retry", [True, False])
def test_only_return_recovered_frame_with_all_seen_entries_and_folders(retry):
    page = _retry_page()
    old = dict(_RETRY_PAPER, title="原题目", body_text="正在加载")
    first = dict(
        _FOLDER, entries=[_ROW, old], folders=[(_SUBFOLDER + "&mode=reset", "旧名称")], busy=True
    )
    partial = dict(_FOLDER, entries=[_ROW], folders=[])
    if retry:
        _frames(page, _ROOT, first, partial, on_retry=_FOLDER)
    else:
        _frames(page, _ROOT, first, partial, partial, _FOLDER)
    scan = _scan(page)
    assert page.visits == [_HOME, _ROOT] + ([_ROOT] if retry else []) + [_CHILD, _SUBFOLDER]
    assert scan.retries == int(retry) and not scan.errors
    assert [(r.title, r.body_text) for r in scan.entries] == [
        ("报告", ""),
        ("报告", "提交截止时间"),
    ]


def test_permanent_menu_failure_preserves_retry_count():
    page = _retry_page()
    page.evaluate.return_value = None
    page.evaluate.side_effect = None
    scan = _scan(page)
    assert page.visits == [_HOME, _HOME]
    assert scan.retries == 1 and scan.errors and not scan.pages


def test_final_body_timeout_still_reads_safe_links_and_subfolders():
    page = _retry_page()
    evaluate = page.evaluate.side_effect

    def unreadable(script, *args):
        if page.url == _ROOT:
            raise PWTimeout("不应暴露异常原文")
        return evaluate(script, *args)

    def links(selector, script):
        if "bbcswebdav" in selector:
            if page.url == _ROOT:
                return [(f"{BASE}/bbcswebdav/root", f"root{page.visits.count(_ROOT)}.pdf")]
            if page.url == _SUBFOLDER:
                return [(f"{BASE}/bbcswebdav/child", "child.pdf")]
        elif page.url == _ROOT:
            return [(_SUBFOLDER, "补充要求")]
        return []

    page.evaluate.side_effect = unreadable
    page.eval_on_selector_all.side_effect = links
    scan = _scan(page, files=True)
    assert page.visits == [_HOME, _ROOT, _ROOT, _CHILD, _SUBFOLDER]
    assert scan.retries == 1 and scan.errors == ["作业 正文加载超时"]
    assert [file.name for file in scan.files] == ["root2.pdf", "child.pdf"]


@pytest.mark.parametrize(
    "target", [_SUBFOLDER, _ROOT.replace("_1_1", "_9_1"), BASE + "/webapps/login/"]
)
def test_body_timeout_followed_by_redirect_cannot_recover_links(target):
    page = _retry_page()
    evaluate = page.evaluate.side_effect
    visited = []

    def redirected(script, *args):
        if page.url == _ROOT:
            if page.visits.count(_ROOT) == 2:
                page.url = target
            raise PWTimeout("超时")
        return evaluate(script, *args)

    def links(selector, script):
        visited.append(page.url)
        return []

    page.evaluate.side_effect = redirected
    page.eval_on_selector_all.side_effect = links
    scan = _scan(page, files=True)
    assert set(visited) == {_CHILD}
    assert scan.errors and scan.retries == 1 and not scan.files


def test_body_recovery_does_not_mix_attempts():
    page = _retry_page()
    evaluate = page.evaluate.side_effect
    reads = 0

    def retry(script, *args):
        nonlocal reads
        if page.url == _ROOT:
            reads += 1
            if reads == 2:
                raise PWTimeout("超时")
            if reads == 1:
                return dict(evaluate(script, *args), entries=[dict(_ROW, title="未加载完")])
        return evaluate(script, *args)

    page.evaluate.side_effect = retry
    scan = _scan(page)
    assert scan.retries == 1 and not scan.errors
    assert [row.title for row in scan.entries] == ["报告"]


@pytest.mark.parametrize("status", [401, 403, 404, 429, 501])
def test_non_transient_http_does_not_retry(status):
    page = _retry_page()
    goto = page.goto.side_effect

    def denied(url, **kwargs):
        response = goto(url, **kwargs)
        if url == _ROOT:
            response.status = status
        return response

    page.goto.side_effect = denied
    scan = _scan(page)
    assert page.visits == [_HOME, _ROOT, _CHILD]
    assert not scan.retries and scan.errors == [f"作业 HTTP {status}"]


def test_login_redirect_and_browser_close_not_retried():
    page = _retry_page()
    page.url = BASE + "/webapps/login/"
    page.goto.side_effect = None
    page.goto.return_value = SimpleNamespace(status=200)
    scan = _scan(page)
    assert scan.errors and not scan.retries and page.goto.call_count == 1
    closed = type("TargetClosedError", (PWError,), {"__module__": "playwright._impl._errors"})
    assert not is_transient(closed("net::ERR_CONNECTION_RESET"))
    assert not is_transient(AuthError("登录失效"))
    assert not is_transient(NetworkError("跳转到了其他课程"))
    assert not is_transient(PWError("net::ERR_CERT_AUTHORITY_INVALID"))


# 课程发现


def test_portal_waits_for_all_ids_and_keeps_nonempty_titles():
    page = _visiting_page()
    first = (_HOME, "TST1001")
    second = (_HOME.replace("_1_1", "_2_1"), "TST1002")
    full = {"busy": False, "links": [(_HOME, ""), first, second]}
    page.eval_on_selector_all.side_effect = [
        {"busy": True, "links": [first, second]},
        {"busy": False, "links": [first]},
        {"busy": False, "links": [first]},
        full,
        full,
    ]
    courses = scraper.scrape_courses(page, "all", Console(quiet=True))
    assert [c.code for c in courses] == ["TST1001", "TST1002"]
    assert page.visits == [PORTAL_COURSES]


@pytest.mark.parametrize("disappears", ["before_idle", "during_idle"])
def test_portal_keeps_ids_seen_while_waiting_for_network(disappears):
    page = _visiting_page()
    first = (_HOME, "TST1001")
    second = (_HOME.replace("_1_1", "_2_1"), "TST1002")
    links: list[tuple[str, str]] = [first, second] if disappears == "before_idle" else [first]

    def wait(state, timeout):
        if disappears == "during_idle" and page.wait_for_load_state.call_count == 1:
            links.append(second)
            raise PWTimeout("网络仍忙")
        links[:] = [first]

    page.wait_for_load_state.side_effect = wait
    page.eval_on_selector_all.side_effect = lambda *_: {"busy": False, "links": list(links)}
    with pytest.raises(TransientReadError, match="课程列表"):
        scraper.scrape_courses(page, "all", Console(quiet=True))
    assert page.visits == [PORTAL_COURSES]


@pytest.mark.parametrize("reverse", [True, False])
def test_portal_uses_course_name_for_filtered_scan(reverse):
    page = _visiting_page()
    url = f"{BASE}/webapps/blackboard/execute/launcher?id=_1_1&type=Course"
    links = [
        (_HOME, "打开课程"),
        (url, "TST1001: Introduction"),
        (_HOME.replace(BASE, "https://example.invalid"), "TST1002"),
        (_HOME.replace("Course", "Organization"), "TST1003"),
        (_HOME.replace("blackboard", "other"), "TST1004"),
    ]
    page.eval_on_selector_all.return_value = {
        "busy": False,
        "links": links[::-1] if reverse else links,
    }
    found = scraper.scrape_courses(page, ["TST1001"], Console(quiet=True))
    assert [(c.bb_id, c.title) for c in found] == [("_1_1", "TST1001: Introduction")]


def test_portal_losing_course_code_cannot_return_a_generic_link():
    page = _visiting_page()
    page.eval_on_selector_all.side_effect = chain(
        [{"busy": True, "links": [(_HOME, "TST1001")]}],
        repeat({"busy": False, "links": [(_HOME, "打开课程")]}),
    )
    with pytest.raises(TransientReadError, match="课程列表"):
        scraper.scrape_courses(page, ["TST1001"], Console(quiet=True))
    assert page.visits == [PORTAL_COURSES]


@pytest.mark.parametrize("status", [206, 403, 503])
def test_portal_error_response_does_not_accept_a_partial_list(status):
    page = _visiting_page()
    page.goto.side_effect = None
    page.goto.return_value = SimpleNamespace(status=status)
    page.url = PORTAL_COURSES
    page.eval_on_selector_all.return_value = {"busy": False, "links": [(_HOME, "TST1001")]}
    with pytest.raises(NetworkError, match=f"HTTP {status}"):
        scraper.scrape_courses(page, "all", Console(quiet=True))
    page.goto.assert_called_once()


@pytest.mark.parametrize("failure", ["timeout", "missing"])
def test_unconfirmed_portal_load_is_not_an_empty_list(failure):
    page = _visiting_page()
    page.goto.side_effect = PWTimeout("加载超时") if failure == "timeout" else None
    page.goto.return_value = None
    page.url = PORTAL_COURSES
    with pytest.raises(TransientReadError, match="门户"):
        scraper.scrape_courses(page, "all", Console(quiet=True))
    page.goto.assert_called_once()
    page.eval_on_selector_all.assert_not_called()


@pytest.mark.parametrize(
    "destination",
    [
        BASE + "/webapps/login/",
        PORTAL_HOME,
        PORTAL_COURSES + "&tab_tab_group_id=_1_1",
        PORTAL_COURSES.replace(BASE, "https://example.invalid"),
    ],
)
def test_portal_redirect_while_reading_cannot_return_courses(destination):
    page = _visiting_page()

    def change(*_):
        page.url = destination
        return {"busy": False, "links": [(_HOME, "TST1001")]}

    page.eval_on_selector_all.side_effect = change
    with pytest.raises(NetworkError, match="门户"):
        scraper.scrape_courses(page, "all", Console(quiet=True))
    assert page.visits == [PORTAL_COURSES]


@pytest.mark.parametrize("other", ["", "_2_1extra", "_2_1&id=_3_1", "_2_1&id="])
def test_invalid_course_id_never_silently_narrows_the_list(other):
    page = _visiting_page()
    page.eval_on_selector_all.return_value = {
        "busy": False,
        "links": [(_HOME, "TST1001"), (_HOME.replace("_1_1", other), "TST1002")],
    }
    with pytest.raises(TransientReadError, match="课程列表"):
        scraper.scrape_courses(page, "all", Console(quiet=True))
    assert page.visits == [PORTAL_COURSES]


@pytest.mark.parametrize("link", [_HOME, _HOME.replace("_1_1", "")])
def test_portal_partial_list_cannot_be_replaced_by_homepage(link):
    page = _visiting_page()
    course = (link, "TST1001")
    page.eval_on_selector_all.side_effect = chain(
        [{"busy": True, "links": [course]}], repeat({"busy": False, "links": []})
    )
    with pytest.raises(TransientReadError, match="课程列表"):
        scraper.scrape_courses(page, "all", Console(quiet=True))
    assert page.visits == [PORTAL_COURSES]


def test_empty_portal_allows_homepage_fallback():
    page = _visiting_page()
    page.eval_on_selector_all.side_effect = lambda *_: {
        "busy": False,
        "links": [(_HOME, "TST1001")] if page.url == PORTAL_HOME else [],
    }
    courses = scraper.scrape_courses(page, "all", Console(quiet=True))
    assert [c.code for c in courses] == ["TST1001"]
    assert page.visits == [PORTAL_COURSES, PORTAL_HOME]


# To Do 和公告的加载状态


def _notice_page():
    page = Mock()
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url)
    return page


def _section(name, *titles):
    return {
        "id": name,
        "busy": False,
        "empty": not titles,
        "counts": [[len(titles), len(titles)]] if titles else [],
        "dates": len(titles),
        "entries": [{"title": t, "due_text": "Due 04/15/2098"} for t in titles],
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"busy": True},
        {"empty": True},
        {"id": "pastDueView"},
        {"counts": [[2, 1]]},
        {"counts": [[1, 0], [1, 2]]},
        {"counts": [[None, 0]]},
        {"counts": ["ref: <Node>"]},
        {"dates": 2},
        {"entries": [{"title": "", "due_text": "TBA"}]},
        {"entries": [{"title": "未加载", "due_text": ""}]},
        {"entries": [], "counts": [], "dates": 0},
    ],
)
def test_incomplete_view_rejects_snapshot(changes):
    view = _section("dueView", "小作业")
    page = _notice_page()
    page.eval_on_selector_all.return_value = [_section("pastDueView"), {**view, **changes}]
    with pytest.raises(scraper.IncompleteDueError):
        scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))


def test_partial_group_survives_as_preview(cli, monkeypatch, previous):
    """双源均不完整时仍返回读到的条目，避免把它与完全无数据混为一谈。"""
    before = file_snapshot(previous)
    row = {"title": "小作业", "due_text": "TBA"}
    view = dict(_section("dueView", "小作业"), counts=[[2, 1]], entries=[row])
    page = _notice_page()
    page.eval_on_selector_all.return_value = [_section("pastDueView"), view]
    # 走真实抓取和解析逻辑，仅替换浏览器返回的 DOM 快照。
    monkeypatch.setattr(service.launcher, "connect", lambda *a: nullcontext((None, None, page)))
    monkeypatch.setattr(scraper, "scrape_announcement_entries", raise_timeout)
    monkeypatch.setattr(scraper, "scrape_due_items", scrape_due_items)
    result = cli(["--json", "due", "--root", str(previous.parent), "--course", "CSC5010"])
    assert result.exit_code == 0
    assert "分组标有 2 项" in result.stderr
    assert result.json()["due_complete"] is False
    assert result.json()["items"][0]["title"] == "小作业"
    assert file_snapshot(previous) == before


@pytest.mark.parametrize("blocked", [False, True])
def test_lazy_group_clicked_at_most_once_across_retries(blocked):
    """无法补齐时仍返回可识别的预览，同页复查也不重复点击原组。"""
    page = _notice_page()
    view = dict(_section("dueView", "Report"), collapsed=True, counts=[[1, 1], [1, 0]])
    page.eval_on_selector_all.return_value = [_section("pastDueView"), view]
    button = page.evaluate_handle.return_value.get_property.return_value.as_element.return_value
    button.get_attribute.return_value = "future"
    if blocked:
        page.evaluate.return_value = False
    reader = PageReader(page)
    with pytest.raises(scraper.IncompleteDueError, match="分组标有") as captured:
        reader.read(scrape_due_items, _COURSE, Console(quiet=True))
    assert reader.retries == 1
    assert [item.title for item in captured.value.items] == ["Report"]
    button.hover.assert_called_once_with(timeout=500)
    page.evaluate.assert_called_once_with(
        todos._COLLAPSED_GROUP, [_HOME, "dueView", [], page.evaluate_handle.return_value]
    )
    button.click.assert_not_called()


@pytest.mark.parametrize("after_hover", ["changed", "redirect", "blocked"])
def test_expansion_rechecks_the_original_button_after_hover(after_hover):
    page = _notice_page()
    page.url = _HOME
    button = page.evaluate_handle.return_value.get_property.return_value.as_element.return_value
    button.get_attribute.return_value = "future"
    if after_hover == "redirect":
        button.hover.side_effect = lambda **kw: setattr(page, "url", _HOME.replace("_1_1", "_2_1"))
    elif after_hover == "blocked":
        button.hover.side_effect = PWTimeout("控件已被遮挡")
    else:
        page.evaluate.return_value = False
    attempted: set[str] = set()
    with pytest.raises(NetworkError) if after_hover == "redirect" else nullcontext():
        todos._expand_due_group(page, _COURSE, "dueView", attempted)
    assert attempted == {"future"}
    button.hover.assert_called_once_with(timeout=500)
    assert page.evaluate.call_count == int(after_hover == "changed")
    button.click.assert_not_called()


@pytest.mark.parametrize("resolution", ["lost", "replaced", "zero", "loaded", "skeleton"])
def test_unknown_group_must_be_accounted_for_across_retries(resolution):
    page = _notice_page()
    past = _section("pastDueView")
    first = _section("dueView", "HW 1")
    ids = ["week", "future"]
    unknown = dict(
        first, counts=[[1, 1], [None, 0]], group_ids=[] if resolution == "skeleton" else ids
    )
    next_view = {
        "lost": first,
        "replaced": dict(first, counts=[[1, 1], [0, 0]], group_ids=["week", "today"]),
        "zero": dict(first, counts=[[1, 1], [0, 0]], group_ids=ids),
        "skeleton": dict(first, counts=[[1, 1], [0, 0]], group_ids=ids),
        "loaded": dict(_section("dueView", "HW 1", "HW 2"), counts=[[1, 1], [1, 1]], group_ids=ids),
    }[resolution]
    page.eval_on_selector_all.side_effect = chain([[past, unknown]], repeat([past, next_view]))
    reader = PageReader(page)
    if resolution in {"lost", "replaced"}:
        with pytest.raises(scraper.IncompleteDueError, match="分组消失"):
            reader.read(scrape_due_items, _COURSE, Console(quiet=True))
        assert reader.retries == 1
    else:
        items = reader.read(scrape_due_items, _COURSE, Console(quiet=True))
        assert [item.title for item in items] == (
            ["HW 1", "HW 2"] if resolution == "loaded" else ["HW 1"]
        )
        assert reader.retries == 0


def test_rechecking_pending_todo_keeps_expanded_group(tmp_path):
    page = _notice_page()
    past = _section("pastDueView")
    collapsed = dict(_section("dueView", "HW 1"), collapsed=True, counts=[[1, 1], [1, 0]])
    open_group = dict(_section("dueView", "HW 1", "HW 2"), counts=[[1, 1], [1, 1]])
    complete = dict(_section("dueView", "HW 1", "HW 2", "HW 3"), counts=[[1, 1]] * 3)
    page.eval_on_selector_all.side_effect = [
        [past, collapsed],
        [past, open_group],
        [past, open_group],
        [past, complete],
        [past, complete],
    ]
    button = page.evaluate_handle.return_value.get_property.return_value.as_element.return_value
    button.get_attribute.return_value = "future"
    path = tmp_path / "due.md"
    old = scraper.parse_due_entries([{"title": "HW 3", "due_text": "Due 04/15/2098"}], _COURSE)
    due.write_due_markdown(path, [_COURSE], old)
    expected = due.pending_todos(path)[_COURSE.bb_id]
    reader = PageReader(page)
    rows, error = scan_home.read_todos(reader, _COURSE, Console(quiet=True), expected)
    assert not error and {i.title for i in rows} == {"HW 1", "HW 2", "HW 3"}
    assert reader.retries == 1 and page.goto.call_count == 1
    button.hover.assert_called_once_with(timeout=500)
    page.evaluate.assert_called_once_with(
        todos._COLLAPSED_GROUP, [_HOME, "dueView", [], page.evaluate_handle.return_value]
    )
    button.click.assert_not_called()


_TODO_REFRESH = [
    pytest.param(["26 23:59:59"], ["26 23:59"], False, id="seconds-lost"),
    pytest.param(["26 23:59"], ["26"], False, id="minutes-lost"),
    pytest.param(["26", "27"], ["26", "26"], False, id="duplicate-day"),
    pytest.param(["26 17:00", "26 18:00"], ["26 18:00", "26 18:00"], False, id="duplicate-time"),
    pytest.param(["26 17:00", "26 18:00"], ["26 17:00", "26 17:00:00"], False, id="same-minute"),
    pytest.param(["26 17:00", "26 17:00:00"], ["26 17:00:00"] * 2, True, id="more-precise"),
    pytest.param(["26 17:00:01", "26 17:00:02"], ["26 17:00:01"] * 2, False, id="distinct-seconds"),
    pytest.param(["26 17:00"], ["26 18:00"], True, id="changed-clock"),
    pytest.param(["26 17:00"], ["27"], True, id="rescheduled"),
]


def _lab_view(stamps):
    view = _section("dueView", *(["Lab 2"] * len(stamps)))
    for entry, stamp in zip(view["entries"], stamps, strict=True):
        day, _, clock = stamp.partition(" ")
        entry["due_text"] = f"Due 04/{day}/2098 {clock}".strip()
    return view


@pytest.mark.parametrize(("first", "revised", "intact"), _TODO_REFRESH)
def test_todo_poll_checks_distinct_deadlines(first, revised, intact):
    """首帧已读到的同日时刻和同名多项不能被后续稳定的重复行抵消。"""
    page = _notice_page()
    past = _section("pastDueView")
    later = _lab_view(revised)
    page.eval_on_selector_all.side_effect = chain([[past, _lab_view(first)]], repeat([past, later]))
    if intact:
        items = scrape_due_items(page, _COURSE, Console(quiet=True))
        assert items == scraper.parse_due_entries(later["entries"], _COURSE)
    else:
        with pytest.raises(scraper.IncompleteDueError):
            scrape_due_items(page, _COURSE, Console(quiet=True))


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize(("first", "revised", "intact"), _TODO_REFRESH)
def test_todo_recheck_cannot_trade_new_deadlines_for_old_task(
    cli, courses, tmp_path, monkeypatch, command, first, revised, intact
):
    """跳过 DOM 轮询，单独验证服务层复查找回 Lab 1 后仍保护首读的 Lab 2。"""
    courses[:] = courses[:1]
    course = courses[0]
    path = tmp_path / "due.md"
    old = scraper.parse_due_entries(_section("dueView", "Lab 1")["entries"], course)
    path.write_text("手写笔记\n", encoding="utf-8")
    due.write_due_markdown(path, courses, old)
    before = file_snapshot(path)
    initial = scraper.parse_due_entries(_lab_view(first)["entries"], course)
    recovered = old + scraper.parse_due_entries(_lab_view(revised)["entries"], course)
    read = Mock(side_effect=[initial, recovered])
    monkeypatch.setattr(scraper, "scrape_due_items", read)
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [coverage] = data["due_coverage"]
    assert read.call_count == 2 and coverage["page_retries"] == 1
    assert coverage["todo_ok"] is intact and data["due_complete"] is intact
    rows = data["items" if command == "due" else "due_items"]
    assert rows == [item.as_dict() for item in (recovered if intact else initial)]
    if intact:
        assert not coverage["todo_error"] and data["due_file_status"] == "written"
        assert "Lab 2" in path.read_text(encoding="utf-8")
    else:
        assert coverage["todo_error"] and data["due_file_status"] == "skipped_incomplete"
        assert file_snapshot(path) == before


def test_lazy_group_checks_course_before_click():
    page = _notice_page()
    view = dict(_section("dueView", "Report"), collapsed=True, counts=[[1, 1], [1, 0]])
    page.eval_on_selector_all.return_value = [_section("pastDueView"), view]
    button = page.evaluate_handle.return_value.get_property.return_value.as_element.return_value

    def redirect(_attribute):
        page.url = _HOME.replace("_1_1", "_2_1")
        return "future"

    button.get_attribute.side_effect = redirect
    with pytest.raises(NetworkError, match="离开了当前课程"):
        scrape_due_items(page, _COURSE, Console(quiet=True))
    page.evaluate.assert_not_called()
    button.click.assert_not_called()


def test_mixed_empty_groups_are_not_an_empty_section():
    """同一分区有四个分组，两个空组与两个有作业的组可以同时存在。"""
    page = _notice_page()
    view = _section("dueView", "Report", "Code")
    view["counts"] = [[0, 0], [1, 1], [0, 0], [1, 1]]

    def snapshot(selector, script):
        # 分组自己的空提示不能被提升到整个分区。
        assert "root.querySelectorAll('.noItems')" in script
        assert "node.closest('ul.blockGroups > li')" in script
        return [_section("pastDueView"), view]

    page.eval_on_selector_all.side_effect = snapshot
    items = scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))
    assert {row.title for row in items} == {"Report", "Code"}
    # 外层明确为空或任一组计数缺失时仍要保护旧清单。
    for changes in ({"empty": True}, {"counts": [[0, 0], [2, 1], [0, 0], [1, 1]]}):
        page.eval_on_selector_all.side_effect = None
        page.eval_on_selector_all.return_value = [_section("pastDueView"), {**view, **changes}]
        with pytest.raises(scraper.IncompleteDueError):
            scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))


def test_complete_groups_validate_before_deduplication():
    page = _notice_page()
    row = {"title": "小作业", "due_text": "TBA"}
    page.eval_on_selector_all.return_value = [
        dict(_section("pastDueView"), empty=False, counts=[[0, 0]]),
        {
            "id": "dueView",
            "busy": False,
            "empty": False,
            "counts": [[1, 1], [1, 1]],
            "dates": 2,
            "entries": [row, row],
        },
    ]
    items = scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))
    assert len(items) == 1 and items[0].due_text == "TBA" and items[0].due_date is None


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        [{"title": "论文", "body_markdown": "周五交"}],
        [{"title": "", "body_markdown": "", "posted_to": "CEC5000"}],
    ],
)
def test_unreadable_announcements_are_not_empty(snapshot):
    page = _notice_page()
    page.eval_on_selector_all.return_value = snapshot
    with pytest.raises(TransientReadError, match="公告"):
        scraper.scrape_announcement_entries(page)


def test_announcements_wait_for_explicit_empty_state():
    page = _notice_page()
    page.eval_on_selector_all.side_effect = [None, [], []]
    assert scrape_announcement_entries(page) == []
    assert page.eval_on_selector_all.call_count == 3


@pytest.mark.parametrize("source", ["todo", "announcement"])
def test_redirect_during_render_never_attributes_another_course(source):
    """导航成功后仍可能跳转。错误页面上的有效内容不得进入预览。"""
    page = _notice_page()

    def redirect(*args):
        page.url = BASE + "/webapps/blackboard/execute/"
        if source == "todo":
            page.url += "modulepage/view?course_id=_2_1"
            return [_section("pastDueView"), _section("dueView", "Report")]
        page.url += "announcement?method=search&context=mybb&viewChoice=2"
        return []

    page.eval_on_selector_all.side_effect = redirect
    with pytest.raises(NetworkError) as captured:
        if source == "todo":
            scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))
        else:
            scrape_announcement_entries(page)
    assert not isinstance(captured.value, TransientReadError)


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("source", ["todo", "announcement"])
@pytest.mark.parametrize("scenario", ["late", "retry", "incomplete"])
def test_batched_page_reads_protect_existing_files(
    cli, command, courses, tmp_path, monkeypatch, source, scenario
):
    """首批自洽的数据不能丢掉 Report 或第二份作业。失败时保留其他来源的预览。"""
    courses[:] = courses[:1]
    course = courses[0]
    page = _notice_page()
    page.wait_for_load_state.side_effect = PWTimeout("页面未空闲")
    ctx = SimpleNamespace(browser=None, request=None)
    monkeypatch.setattr(service.launcher, "connect", lambda *a: nullcontext((None, ctx, page)))
    monkeypatch.setattr(scraper, "scrape_due_items", scrape_due_items)
    monkeypatch.setattr(scraper, "scrape_announcement_entries", scrape_announcement_entries)
    views = [_section("pastDueView"), _section("dueView", "Report")]
    notices = [
        {
            "posted_to": course.title,
            "title": f"Assignment {n}",
            "body_markdown": f"Due April {n}, 2098.",
        }
        for n in (1, 2)
    ]
    complete = {"todo": views, "announcement": notices}
    visits = {"todo": 0, "announcement": 0}
    frames = cycle([complete[source]])

    def navigate(url, **kw):
        if "launcher?" in url:
            page.url = BASE + "/webapps/blackboard/execute/modulepage/view?course_id=_1_1"
            visits["todo"] += 1
        else:
            page.url = url
            visits["announcement"] += 1

    def read(selector, script):
        current = "todo" if "dueView" in selector else "announcement"
        if current != source or (scenario == "retry" and visits[current] == 2):
            return complete[current]
        return next(frames)

    page.goto.side_effect = navigate
    page.eval_on_selector_all.side_effect = read
    args = ["--json", command, "--root", str(tmp_path)]
    assert cli(args).json()["due_file_status"] == "written"
    path = tmp_path / "due.md"
    notice_path = tmp_path / course.code / "announcements.md"
    if command == "due":
        notice_path.parent.mkdir()
        notice_path.write_text("上次公告", encoding="utf-8")
    prior, old_notices = file_snapshot(path), file_snapshot(notice_path)
    titles = {"Report", "Assignment 1", "Assignment 2"}
    assert all(t in prior[0].decode() for t in titles)
    visits = dict.fromkeys(visits, 0)
    full = complete[source]
    partial = full[:1]
    if scenario == "late":
        # 两帧一致，第三帧才出现第二分区或第二条公告。
        frames = iter([partial, partial, full, full, full])
    elif source == "todo":
        frames = cycle([partial])
    else:
        # 条数不变，正文一直在变化。
        frames = cycle([partial, [dict(notices[0], body_markdown="Due April 5, 2098.")]])
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    items = data["items" if command == "due" else "due_items"]
    assert sum(visits.values()) == 2 + (scenario != "late")
    assert visits[source] == 1 + (scenario != "late")
    assert file_snapshot(path) == prior
    assert file_snapshot(notice_path) == old_notices
    if scenario == "incomplete":
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert not data["due_coverage"][0][source + "_ok"]
        if source == "announcement":
            assert {i["title"] for i in items} == {"Report"}
        else:
            assert {i["title"] for i in items} == titles - {"Report"}
            if command == "run":
                # 只有 To Do 失败。公告确有变化时仍可独立更新。
                notices[0]["body_markdown"] = "Due April 6, 2098."
                assert cli(args).json()["due_file_status"] == "skipped_incomplete"
                assert "Due April 6, 2098." in notice_path.read_text(encoding="utf-8")
                assert file_snapshot(path) == prior
    else:
        assert data["due_complete"] and data["due_file_status"] == "unchanged"
        assert {i["title"] for i in items} == titles


@pytest.mark.parametrize("source", ["todo", "announcement"])
def test_disappearing_rows_do_not_become_a_stable_empty_page(source):
    page = _notice_page()
    if source == "todo":
        empty = [_section("pastDueView"), _section("dueView")]
        full = [empty[0], _section("dueView", "Report")]
    else:
        empty = []
        full = [
            {"title": "Assignment 1", "posted_to": "CSC5010", "body_markdown": "Due April 1, 2098."}
        ]
    page.eval_on_selector_all.side_effect = [full, *[empty] * 20]
    with pytest.raises(TransientReadError, match="消失"):
        if source == "todo":
            scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))
        else:
            scrape_announcement_entries(page)


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("scenario", ["body", "notice", "group", "task", "date", "row"])
def test_shrinking_page_must_recover_on_retry(
    cli, monkeypatch, command, scenario, courses, previous
):
    """第一次导航只在首帧看到完整线索。局部重试也必须补齐，不能接受稳定的残页。"""
    course = courses[0]
    page = _notice_page()
    ctx = SimpleNamespace(browser=None, request=None)
    monkeypatch.setattr(service.launcher, "connect", lambda *a: nullcontext((None, ctx, page)))
    notices = previous.parent / course.code / "announcements.md"
    notices.parent.mkdir()
    notices.write_text("上次的公告", encoding="utf-8")
    before = file_snapshot(previous), file_snapshot(notices)
    if scenario in {"body", "notice"}:
        source = "announcement"
        monkeypatch.setattr(scraper, "scrape_announcement_entries", scrape_announcement_entries)
        a, b = [
            {
                "posted_to": course.title,
                "title": f"Assignment {i}",
                "body_markdown": "Due April 1, 2098.",
            }
            for i in (1, 2)
        ]
        first = [a]
        partial = [dict(a, body_markdown="")] if scenario == "body" else [b]
        complete = [b, a]
        expected = {"Assignment 1", "Assignment 2"}
    else:
        source = "todo"
        monkeypatch.setattr(scraper, "scrape_due_items", scrape_due_items)
        past = _section("pastDueView")
        report = _section("dueView", "Report")
        both = dict(_section("dueView", "Report", "Code"), counts=[[1, 1], [1, 1]])
        first = [past, report]
        partial = [past, report]
        if scenario == "group":
            first = [past, dict(report, counts=[[1, 1], [1, 0]])]
        elif scenario == "task":
            partial = [past, _section("dueView", "Code")]
        elif scenario == "date":
            partial = [past, dict(report, entries=[{"title": "Report", "due_text": "TBA"}])]
        else:
            first = [past, both]
        complete = [past, both]
        expected = {"Report", "Code"}

    def read(selector, script):
        if courses[1].bb_id in page.url:
            return [_section("pastDueView"), _section("dueView")]
        if recover and page.goto.call_count == 2:
            return complete
        return next(frames)

    page.eval_on_selector_all.side_effect = read
    for recover in (False, True):
        page.goto.reset_mock()
        frames = chain([first], repeat(partial))
        result = cli(["--json", command, "--root", str(previous.parent)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        assert page.goto.call_count == (3 if source == "todo" else 2)
        assert data["due_coverage"][0][source + "_ok"] is recover
        assert data["due_complete"] is recover
        items = data["items" if command == "due" else "due_items"]
        if recover:
            assert data["due_file_status"] == "written"
            assert {item["title"] for item in items} == expected
            assert all(title in previous.read_text(encoding="utf-8") for title in expected)
        else:
            assert data["due_file_status"] == "skipped_incomplete"
            assert (file_snapshot(previous), file_snapshot(notices)) == before
            assert len(items) < len(expected)


def test_duplicate_rows_are_checked_before_deduplication():
    page = _notice_page()
    a = {"posted_to": "CSC5010", "title": "Reminder", "body_markdown": "Due April 1, 2098."}
    b = dict(a, posted_to="CEC5000")
    page.eval_on_selector_all.side_effect = chain([[a, a, b]], repeat([a, b, b]))
    with pytest.raises(TransientReadError, match="消失"):
        scrape_announcement_entries(page)
    past = _section("pastDueView")
    initial = [past, _section("dueView", "Code", "Code", "Report")]
    changed = [past, _section("dueView", "Code", "Report", "Report")]
    page.eval_on_selector_all.side_effect = chain([initial], repeat(changed))
    with pytest.raises(scraper.IncompleteDueError, match="消失"):
        scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))


def test_busy_notice_list_retains_recognizable_rows_and_declared_size_only():
    page = _notice_page()
    a = {"posted_to": "CSC5010", "title": "Report", "body_markdown": "Due April 1, 2098."}
    b = dict(a, title="Slides")
    busy = {"entries": [a], "expected": 2}
    for partial in ([a], [b, b]):
        page.eval_on_selector_all.side_effect = chain([busy], repeat(partial))
        with pytest.raises(TransientReadError, match="消失"):
            scrape_announcement_entries(page)
    page.eval_on_selector_all.side_effect = [busy, [a], [a, b], [a, b]]
    assert scrape_announcement_entries(page) == [a, b]
    page.eval_on_selector_all.side_effect = [{"entries": [], "expected": 0}, [], []]
    assert scrape_announcement_entries(page) == []


def test_late_body_and_revised_dates_are_allowed_in_one_complete_frame():
    page = _notice_page()
    notice = {"posted_to": "CSC5010", "title": "Reminder", "body_markdown": ""}
    full = [dict(notice, body_markdown="Due April 1, 2098.")]
    page.eval_on_selector_all.side_effect = [[notice], full, full]
    assert scrape_announcement_entries(page) == full
    past = _section("pastDueView")
    early = [past, _section("dueView", "Report")]
    late = [past, _section("dueView", "Code", "Report")]
    late[1]["entries"][1]["due_text"] = "Due 04/16/2098"
    page.eval_on_selector_all.side_effect = [early, late, late]
    items = scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))
    assert [(t.title, t.due_date) for t in items] == [
        ("Code", date(2098, 4, 15)),
        ("Report", date(2098, 4, 16)),
    ]


# 延迟出现的空态


def test_due_waits_for_delayed_explicit_empty_state():
    page = _notice_page()
    complete = [_section("pastDueView"), _section("dueView")]
    shell = [complete[0], dict(complete[1], empty=False)]
    page.eval_on_selector_all.side_effect = [shell, complete, complete]
    assert scrape_due_items(page, Course("_1_1", "TST1001"), Console(quiet=True)) == []
    assert page.goto.call_count == 1 and page.eval_on_selector_all.call_count == 3


def test_todo_empty_sections_wait_for_late_rows_if_network_busy():
    page = _notice_page()
    page.wait_for_load_state.side_effect = PWTimeout("页面未空闲")
    empty = [_section("pastDueView"), _section("dueView")]
    full = [empty[0], _section("dueView", "Report")]
    page.eval_on_selector_all.side_effect = [empty, empty, full, full, full]
    [item] = scrape_due_items(page, Course("_1_1", "CSC5010"), Console(quiet=True))
    assert item.title == "Report" and page.eval_on_selector_all.call_count == 5


# 公告缺项复查和重试边界


def _notice(course, n=1):
    return {
        "posted_to": course.title,
        "posted_on": "March 1, 2098",
        "title": f"Assignment {n}",
        "body_markdown": "Due April 1, 2098.",
    }


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize(
    "case", ["missing", "recovered", "swapped", "failed", "ambiguous", "filtered"]
)
def test_lost_notice_rechecks_only_the_global_page(
    case, command, cli, courses, monkeypatch, tmp_path
):
    a, b = courses
    old, another, new = _notice(a), _notice(a, 2), _notice(a, 3)
    other = _notice(b)
    args = ["--json", command, "--root", str(tmp_path)]
    results = [[old, another, other], [another, new, _notice(b, 4), other]]
    notices = Mock(side_effect=results)
    monkeypatch.setattr(scraper, "scrape_announcement_entries", notices)
    todo = Mock(return_value=[])
    monkeypatch.setattr(scraper, "scrape_due_items", todo)
    assert cli(args).json()["due_complete"]
    path = tmp_path / "due.md"
    path.write_text(path.read_text(encoding="utf-8") + "\n个人笔记\n", encoding="utf-8")
    before = file_snapshot(path)
    notice_a = tmp_path / a.slug / "announcements.md"
    notice_b = tmp_path / b.slug / "announcements.md"
    prior = file_snapshot(notice_a) if command == "run" else None
    # 另一门课有同名任务，不能拿它抵消本课的缺项。复查只替换通过的整门课。
    first = results[1]
    if case == "filtered":
        first.append(dict(old, body_markdown="Details will be announced later."))
    retry = {
        "missing": first,
        "recovered": [old, another, new],
        "swapped": [old, another],
        "failed": TransientReadError("公告页不可用"),
        "ambiguous": [old, another, new, dict(old, posted_to=f"{a.code} {b.code}")],
        "filtered": first,
    }[case]
    notices.side_effect = [first, retry]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert notices.call_count == 3
    assert todo.call_count == 4
    ac, bc = data["due_coverage"]
    assert ac["announcement_rechecks"] == 1
    assert bc["announcement_rechecks"] == 0 and bc["announcement_ok"]
    items = data["items" if command == "due" else "due_items"]
    names = {i["title"] for i in items if i["course_id"] == a.bb_id}
    if case == "recovered":
        assert data["due_complete"] and ac["announcement_ok"] and not ac["announcement_error"]
        assert names == {"Assignment 1", "Assignment 2", "Assignment 3"}
        assert "个人笔记" in path.read_text(encoding="utf-8")
        if command == "run":
            assert "Assignment 3" in notice_a.read_text(encoding="utf-8")
    else:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert not ac["announcement_ok"] and ac["announcement_error"]
        assert names == {"Assignment 2", "Assignment 3"}
        assert file_snapshot(path) == before
        if command == "run":
            assert file_snapshot(notice_a) == prior
    if command == "run":
        assert "Assignment 4" in notice_b.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["due", "run"])
def test_two_losses_share_one_recheck_then_user_can_retire_tasks(
    command, cli, courses, monkeypatch, tmp_path
):
    source = Mock(side_effect=[[_notice(c) for c in courses], [], [], []])
    monkeypatch.setattr(scraper, "scrape_announcement_entries", source)
    args = ["--json", command, "--root", str(tmp_path)]
    assert cli(args).json()["due_complete"]
    path = tmp_path / "due.md"
    before = file_snapshot(path)
    result = cli(args)
    assert result.exit_code == 0 and source.call_count == 3
    assert [r["announcement_rechecks"] for r in result.json()["due_coverage"]] == [1, 1]
    assert not result.json()["due_complete"] and file_snapshot(path) == before
    text = path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **")
    path.write_text(text, encoding="utf-8")
    assert cli(args).json()["due_complete"] and source.call_count == 4
    assert "Congratulations" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("change", ["date", "content", "todo"])
def test_same_assignment_can_change_date_or_gain_a_source(
    command, change, cli, courses, monkeypatch, tmp_path
):
    course = courses[1]
    old = _notice(course)
    new = dict(old, body_markdown="Due April 3, 2098.") if change == "date" else old
    source = Mock(side_effect=[[old], [new]])
    monkeypatch.setattr(scraper, "scrape_announcement_entries", source)
    args = ["--json", command, "--root", str(tmp_path)]
    assert cli(args).json()["due_complete"]
    if change == "content":
        row = ContentEntry(course.bb_id, "_4_1", "Assignment 1", "Submit by April 1, 2098.", "")
        monkeypatch.setattr(
            service.content,
            "scan_content_tree",
            lambda page, c, **kw: ContentScan(entries=[row] if c == course else [], pages=1),
        )
    if change == "todo":
        task = DueItem(
            course.bb_id, course.code, course.title, "HW1", date(2098, 4, 1), sources=("todo",)
        )
        monkeypatch.setattr(
            scraper, "scrape_due_items", lambda page, c, *_: [task] if c == course else []
        )
    data = cli(args).json()
    assert data["due_complete"] and source.call_count == 2
    [item] = data["items" if command == "due" else "due_items"]
    if change == "date":
        assert item["due_date"] == "2098-04-03"
    else:
        assert set(item["sources"]) == {"announcement", change}


@pytest.mark.parametrize("kind", ["quiz", "exam", "assignment"])
def test_final_write_rechecks_managed_rows_and_event_retention(tmp_path, courses, kind):
    course = courses[1]
    day = date(2026, 12, 25)
    item = DueItem(
        course.bb_id,
        course.code,
        course.title,
        "Project_[A]",
        day - timedelta(days=7),
        kind=kind,
        sources=("announcement",),
    )
    path = tmp_path / "due.md"
    assert due.update_due_markdown(path, courses, [item], today=day) == DueFileStatus.WRITTEN
    before = file_snapshot(path)
    for replacement in (
        [],
        [replace(item, course_id=courses[0].bb_id)],
        [replace(item, kind="task", sources=("todo",))],
        [replace(item, title="Project_[B]")],
    ):
        assert (
            due.update_due_markdown(path, courses, replacement, today=day)
            == DueFileStatus.SKIPPED_INCOMPLETE
        )
        assert file_snapshot(path) == before
    status = due.update_due_markdown(path, courses, [], today=day + timedelta(days=1))
    if kind == "assignment":
        assert status == DueFileStatus.SKIPPED_INCOMPLETE and file_snapshot(path) == before
    else:
        assert status == DueFileStatus.WRITTEN


def test_duplicate_events_need_distinct_rows_and_manual_text_is_ignored(tmp_path, courses):
    course = courses[0]
    day = date(2026, 12, 25)
    item = DueItem(
        course.bb_id, course.code, course.title, "Test", day, kind="exam", sources=("announcement",)
    )
    path = tmp_path / "due.md"
    other = replace(item, due_date=day + timedelta(days=1))
    due.update_due_markdown(path, courses, [item, other], today=day)
    text = path.read_text(encoding="utf-8")
    manual = next(line for line in text.splitlines() if line.startswith("- [ ] **"))
    path.write_text(text + "\n" + manual + "\n", encoding="utf-8")
    assert (
        due.update_due_markdown(path, courses, [item], today=day)
        == DueFileStatus.SKIPPED_INCOMPLETE
    )
    assert (
        due.update_due_markdown(
            path, courses, [item, replace(other, due_date=day + timedelta(days=2))], today=day
        )
        == DueFileStatus.WRITTEN
    )
    assert manual in path.read_text(encoding="utf-8").split("<!-- bb-sync:end -->")[1]


def test_retry_scope_isolated_even_after_failure_or_nested_read():
    reader = PageReader(Mock())

    def read(page, retry):
        evidence = read_coverage()
        if not retry:
            assert evidence.covers(["a", "a"])
            raise TransientReadError("暂时断线")
        assert not evidence.covers(["a"])
        assert reader.read(lambda _: read_coverage().covers(["b"]))
        assert evidence.covers(["a", "a"])
        raise RuntimeError("读取失败")

    with pytest.raises(RuntimeError):
        reader.read_attempt(read)
    assert reader.read(lambda _: read_coverage().covers([]))
    assert reader.retries == 1


@pytest.mark.parametrize("command", ["due", "run"])
def test_past_video_is_still_actionable_and_does_not_block_another_course(
    cli, command, courses, monkeypatch, tmp_path
):
    course = courses[0]
    original = dict(
        _notice(course),
        title="Final Project",
        posted_on="November 3, 2025",
        body_markdown="Please submit your introduction video by November 5, 2025.",
    )
    source = Mock(side_effect=[[original], [], []])
    monkeypatch.setattr(scraper, "scrape_announcement_entries", source)
    args = ["--json", command, "--root", str(tmp_path)]
    assert cli(args).json()["due_complete"]
    path = tmp_path / "due.md"
    assert "视频提交" in path.read_text(encoding="utf-8")
    before = file_snapshot(path)
    data = cli(args).json()
    assert not data["due_complete"] and source.call_count == 3
    a, b = data["due_coverage"]
    assert not a["announcement_ok"] and "视频提交" in a["announcement_error"]
    assert b["announcement_ok"] and not b["announcement_rechecks"]
    assert file_snapshot(path) == before


# 页面重绘时保留已见证据

_INTRO = "Please read the guidelines."
_FULL = _INTRO + " Submit your final paper by April 1, 2098 at 17:00."
_REVISED = "Please submit your final paper by April 3, 2098 at 18:00."
_PLAIN = dict(_PAPER, title="Final Paper", icon_alt="", href="", body_text=_INTRO)
_GUIDE = dict(_PAPER, title="Final Paper", body_text=_INTRO)
_NATIVE = dict(_PLAIN, href=BASE + "/webapps/assignment/uploadAssignment?content_id=_4_1")


def _folder(row, *, busy=False):
    return {"entries": [row], "folders": [], "busy": busy, "empty": False}


@pytest.mark.parametrize(
    "original,partial",
    [
        (_GUIDE, _PLAIN),
        (_GUIDE, dict(_GUIDE, href="")),
        (_GUIDE, dict(_GUIDE, icon_alt="")),
        (_NATIVE, _PLAIN),
        (dict(_PLAIN, body_text=_FULL), _PLAIN),
        (dict(_GUIDE, body_text=_FULL), _GUIDE),
        (dict(_NATIVE, body_text=_FULL), dict(_NATIVE, body_text="Submit your final paper.")),
        (
            dict(_PLAIN, body_text=_FULL),
            dict(_PLAIN, body_text="Submit your final paper by April 1, 2098."),
        ),
        (
            dict(_GUIDE, body_text="提交电子版，另须提交纸质版。"),
            dict(_GUIDE, body_text="提交电子版。"),
        ),
    ],
)
def test_content_partial_loss_survives_retry(original, partial):
    page = _retry_page()
    _frames(page, _ROOT, _folder(original, busy=True), _folder(partial))
    scan = _scan(page)
    assert scan.errors and scan.retries == 1 and not scan.entries


@pytest.mark.parametrize("retry", [False, True])
def test_content_rewrite_keeps_only_final_frame(retry):
    page = _retry_page()
    full = _folder(dict(_GUIDE, body_text=_FULL))
    revised = _folder(dict(_GUIDE, body_text=_REVISED, href=_GUIDE["href"] + "&mode=reset"))
    if retry:
        _frames(page, _ROOT, full, _folder(_PLAIN), on_retry=revised)
    else:
        _frames(page, _ROOT, full, revised)
    result = _scan(page)
    assert not result.errors and result.retries == int(retry)
    [entry] = result.entries
    assert entry.body_text == _REVISED


@pytest.mark.parametrize(
    "old,new",
    [
        (_FULL, _INTRO),
        (_FULL + " Use LaTeX.", _FULL),
        (_FULL + " Deadline: April 8, 2098.", _FULL),
        (_FULL, "Submit your final paper by April 1, 2098."),
        (_FULL, "Submit your final paper at 17:00."),
        (_FULL, "We meet on April 1, 2098 at 17:00."),
        ("Please upload your video. Deadline: April 1, 2098.", "Deadline: April 1, 2098."),
        ("请在2098年4月1日晚上8点前提交报告。", "请在2098年4月1日前提交报告。"),
        ("Class on April 1, 2098. Quiz 1 on April 1, 2098.", "Class on April 1, 2098."),
        ("Quiz 1 and Quiz 2 on April 1, 2098.", "Quiz 2 on April 1, 2098."),
        ("Submit HW1 and HW2 by April 1, 2098.", "Submit HW1 by April 1, 2098."),
    ],
)
def test_announcement_cannot_borrow_evidence_from_another_notice(courses, old, new):
    a = dict(_notice(courses[0]), body_markdown=old)
    b = dict(a, posted_on="March 2, 2098", body_markdown=new)
    busy = {"entries": [a, b], "expected": 2}
    partial = [dict(a, body_markdown=new), dict(b, body_markdown=old)]
    page = _notice_page()
    page.eval_on_selector_all.side_effect = chain([busy], repeat(partial))
    with pytest.raises(TransientReadError):
        PageReader(page).read(scrape_announcement_entries)
    assert page.goto.call_count == 2


@pytest.mark.parametrize(
    "task,reminder",
    [
        ("Quiz 1 on", "Quiz #1 on"),
        ("Final exam on", "The final exam is on"),
        ("Assignment 1 due", "Assignment #1 due"),
    ],
)
def test_notice_may_remove_duplicate_reminder_and_revise_date(task, reminder):
    page = _notice_page()
    original = f"{task} April 1, 2098. {reminder} April 1, 2098."
    row = {"posted_to": "CSC5010", "title": "Reminder", "body_markdown": original}
    revised = [dict(row, body_markdown=f"{task} April 3, 2098.")]
    page.eval_on_selector_all.side_effect = [[row], revised, revised]
    assert scrape_announcement_entries(page) == revised


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("source", ["veriguide", "paper", "notice"])
@pytest.mark.parametrize("recover", [True, False])
def test_same_page_loss_protects_files_or_recovers(
    cli, courses, tmp_path, monkeypatch, source, command, recover
):
    courses[:] = courses[:1]
    course = courses[0]
    args = ["--json", command, "--root", str(tmp_path)]
    path = tmp_path / "due.md"
    if source == "notice":
        page = _notice_page()
        row = dict(_notice(course), body_markdown="Due April 1, 2098 at 17:00.")
        revised = dict(row, body_markdown="Due April 3, 2098 at 18:00.")
        frames = repeat([row])

        def read(*args):
            if recover and page.goto.call_count == 2:
                return [revised]
            return next(frames)

        page.eval_on_selector_all.side_effect = read
        monkeypatch.setattr(
            scraper, "scrape_announcement_entries", lambda _: scrape_announcement_entries(page)
        )
        first = cli(args)
        assert first.exit_code == 0 and first.json()["due_complete"]
        before = file_snapshot(path)
        original = (
            file_snapshot(tmp_path / course.slug / "announcements.md") if command == "run" else None
        )
        page.goto.reset_mock()
        frames = chain([[row]], repeat([dict(row, body_markdown="Due April 1, 2098.")]))
        field = "announcement_ok"
    else:
        page = _retry_page()
        original_row = _GUIDE if source == "veriguide" else dict(_PLAIN, body_text=_FULL)
        recovered = _folder(dict(original_row, body_text=_REVISED))
        _frames(
            page,
            _ROOT,
            _folder(original_row),
            _folder(_PLAIN),
            on_retry=recovered if recover else None,
        )
        monkeypatch.setattr(service.content, "scan_content_tree", lambda *a, **kw: _scan(page))
        field = "content_ok"
        before = original = None

    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    coverage = data["due_coverage"][0]
    assert coverage[field] is recover and data["due_complete"] is recover
    if source == "notice":
        assert page.goto.call_count == 2
    else:
        assert coverage["content_retries"] == 1
    if recover:
        [item] = data["items" if command == "due" else "due_items"]
        assert (item["due_date"], item["due_time"]) == ("2098-04-03", "18:00")
        assert "17:00" not in path.read_text(encoding="utf-8")
    else:
        assert data["due_file_status"] == "skipped_incomplete"
        if before:
            assert file_snapshot(path) == before
            if original:
                assert file_snapshot(tmp_path / course.slug / "announcements.md") == original
        else:
            assert not path.exists()


# 正文扫描与失败预览


@pytest.mark.parametrize("command", ["run", "due"])
def test_content_only_once_per_course(cli, command, courses, tmp_path, monkeypatch):
    """来自正文的作业既能落盘，也能通过 CLI 展示。日期要复核不等于扫描失败。"""
    calls = []

    def scan(page, course, *, collect_files, **kw):
        calls.append((course.bb_id, collect_files))
        return ContentScan(entries=[paper_entry(course)], pages=1)

    monkeypatch.setattr(service.content, "scan_content_tree", scan)
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    assert calls == [(c.bb_id, command == "run") for c in courses]
    data = result.json()
    assert data["due_complete"] and data["due_file_status"] == "written"
    assert data["review_count"] == 2 and data["content_failed"] == 0
    assert all(r["content_ok"] and r["content_entries"] == 1 for r in data["due_coverage"])
    items = data["due_items" if command == "run" else "items"]
    assert len(items) == 2 and {i["course_id"] for i in items} == {c.bb_id for c in courses}
    for item in items:
        assert item["provider"] == "veriguide" and item["submission_status"] == "unknown"
        assert item["due_window"] == {"start": "2026-12-10", "end": "2026-12-11"}
        assert item["due_date"] is None and item["needs_review"] and item["evidence"]
        assert item["sources"] == ["content"] and item["source_url"] in result.stderr
    text = (tmp_path / "due.md").read_text(encoding="utf-8")
    assert "2000字" in text and "电子版" in text and "纸质版" in text
    assert "期末论文" in result.stderr and "VeriGuide" in result.stderr


@pytest.mark.parametrize("command", ["run", "due"])
def test_incomplete_content_preserves_old_file_and_previews_entries(
    cli, command, previous, monkeypatch, courses
):
    before = file_snapshot(previous)

    def scan(page, course, **kw):
        if course == courses[1]:
            raise TimeoutError("模拟超时")
        return ContentScan(entries=[paper_entry(course)], errors=["子目录未就绪"], pages=1)

    monkeypatch.setattr(service.content, "scan_content_tree", scan)
    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert data["content_failed"] == 2 and data["failed"] == 0
    assert data["due_coverage"][0]["content_errors"] == ["子目录未就绪"]
    assert "子目录未就绪" in result.stderr and "期末论文" in result.stderr
    assert file_snapshot(previous) == before


def test_content_preview_even_when_both_other_sources_fail(cli, courses, monkeypatch, tmp_path):
    monkeypatch.setattr(service.scraper, "scrape_due_items", raise_timeout)
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", raise_timeout)
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda page, course, **kw: ContentScan(entries=[paper_entry(course)], pages=1),
    )
    result = cli(["--json", "due", "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    assert result.json()["total"] == 2 and not result.json()["due_complete"]
    assert not (tmp_path / "due.md").exists()


@pytest.mark.parametrize("change", ["added", "lost", "precision"])
def test_shared_menu_retry_revalidates_todo(change):
    """菜单复查时不能沿用首次 To Do，也不能用第二次不完整的结果覆盖首次预览。"""
    page = _page({"entries": [], "empty": True, "busy": False})
    evaluate = page.evaluate.side_effect

    def menu(*args):
        if page.url == _HOME and page.visits.count(_HOME) == 1:
            return None
        return evaluate(*args)

    def poll(*args):
        first = page.visits.count(_HOME) == 1
        if change == "precision":
            now = _lab_view(["26 22:00" if first else "26"])
        else:
            now = _section("dueView", "HW 1")
            if first == (change == "lost"):
                now = _section("dueView", "HW 1", "HW 2")
        return [_section("pastDueView"), now]

    page.evaluate.side_effect = menu
    page.eval_on_selector_all.side_effect = poll
    home = scan_home.HomeTodos(Console(quiet=True), {})
    result = scan_content_tree(
        page, _COURSE, max_depth=3, keywords={}, collect_files=False, on_home=home.read
    )
    assert not result.errors and result.retries == 1
    assert page.visits == [_HOME, _HOME, _ROOT]
    items, error, retries = home.results[_COURSE.bb_id]
    assert bool(error) == (change != "added")
    assert retries == 0
    if change == "precision":
        assert items[0].due_time == "22:00"
    else:
        assert [i.title for i in items] == ["HW 1", "HW 2"]


@pytest.mark.parametrize("case", ["unchanged", "clock", "brief", "recovered", "menu"])
def test_shared_home_checks_late_todo_without_reopening(case):
    """菜单等待期间，短暂出现的任务也要纳入覆盖检查，两处重绘不能互相遮蔽。"""
    page = _page({"entries": [], "empty": True, "busy": False})
    evaluate = page.evaluate.side_effect
    polling = False
    samples = 0
    waits = []

    def wait(selector, **kwargs):
        nonlocal polling
        if "listContent.jsp" in selector and page.url == _HOME:
            polling = True

    def poll(*args):
        nonlocal samples
        if polling:
            samples += 1
        stamp = "26 22:00:30"
        if samples and (case == "clock" or (case == "recovered" and samples == 1)):
            stamp = "26 22:00"
        now = _lab_view([stamp])
        if (case == "brief" and samples == 1) or (case == "menu" and samples):
            now = _lab_view([stamp, "27 17:00"])
        return [_section("pastDueView"), now]

    def menu(*args):
        if page.url == _HOME and case == "menu" and samples >= 2:
            return [*evaluate(*args), (_CHILD, "Labs")]
        return evaluate(*args)

    page.wait_for_selector.side_effect = wait
    page.wait_for_timeout.side_effect = lambda ms: waits.append(ms) if page.url == _HOME else None
    page.eval_on_selector_all.side_effect = poll
    page.evaluate.side_effect = menu
    home = scan_home.HomeTodos(Console(quiet=True), {})
    result = scan_content_tree(
        page, _COURSE, max_depth=3, keywords={}, collect_files=False, on_home=home.read
    )
    assert not result.errors and result.retries == 0
    assert page.visits == ([_HOME, _ROOT, _CHILD] if case == "menu" else [_HOME, _ROOT])
    items, error, retries = home.results[_COURSE.bb_id]
    assert bool(error) == (case in {"brief", "clock"})
    assert retries == 0
    assert sorted(i.due_time for i in items) == (
        ["17:00", "22:00:30"] if case == "menu" else ["22:00:30"]
    )
    if case == "unchanged":
        # To Do 首读三帧，菜单两帧。核对未变化的内容不另加延时。
        assert waits == [300, 300, 300]
