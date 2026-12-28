"""Blackboard 重构回归测试：提交安全、内容区防环遍历、公告拆分与 course 命令清理。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard import announcements, scraper, status, submitter
from bb_sync.blackboard.models import Course
from bb_sync.core import service
from bb_sync.core.errors import AuthError, BbSyncError, ExitCode
from bb_sync.core.output import Console


def _fake_target_closed(message: str = "page closed") -> Exception:
    cls = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )
    return cls(message)


# ---------------------------------------------------------------- P0: submitter 安全与错误语义


@pytest.mark.parametrize(
    "redirect_url",
    [
        "https://sts.cuhk.edu.cn/adfs/ls/?SAMLRequest=abc",
        "https://bb.cuhk.edu.cn/webapps/login/?action=relogin",
    ],
)
def test_submit_assignment_redirect_to_login_raises_auth_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, redirect_url: str
) -> None:
    """打开作业页被退回登录页时，应抛 AuthError（退出码 3）而非通用 BbSyncError。"""
    upload = tmp_path / "hw1.pdf"
    upload.write_bytes(b"%PDF-1.4")

    class _LoginRedirectPage:
        def __init__(self) -> None:
            self.url = ""

        def goto(self, _url: str, **_kwargs: object) -> None:
            self.url = redirect_url

        def wait_for_timeout(self, _ms: int) -> None:
            return None

    monkeypatch.setattr(submitter, "_accept_terms_if_needed", lambda _page: False)
    with pytest.raises(AuthError) as excinfo:
        submitter.submit_assignment(
            _LoginRedirectPage(),  # type: ignore[arg-type]
            submitter.build_target("_18482_1", "_691169_1"),
            [upload],
            Console(quiet=True),
        )

    assert excinfo.value.exit_code == ExitCode.AUTH_ERROR
    assert int(excinfo.value.exit_code) == 3
    assert excinfo.value.hint


def test_click_submit_clicks_strictly_once_on_expect_navigation_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AJAX 提交或慢响应导致 expect_navigation 超时时，绝不能二次点击提交按钮。"""

    class _TimeoutNav:
        def __enter__(self) -> _TimeoutNav:
            return self

        def __exit__(self, exc_type: object, _exc: object, _tb: object) -> bool:
            if exc_type is None:
                raise PWTimeout("navigation timed out")
            return False

    page = MagicMock()
    page.expect_navigation.return_value = _TimeoutNav()
    monkeypatch.setattr(submitter, "_first_present", lambda _page, _selectors: "#bottom_Submit")

    submitter._click_submit(page)

    assert page.click.call_count == 1
    page.click.assert_called_once_with("#bottom_Submit")
    page.wait_for_load_state.assert_called_once_with("domcontentloaded", timeout=30000)


def test_click_submit_tolerates_load_state_timeout_without_reclicking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """导航超时后 wait_for_load_state 也超时时，仍只点一次，交由回执轮询确认。"""

    class _TimeoutNav:
        def __enter__(self) -> _TimeoutNav:
            return self

        def __exit__(self, exc_type: object, _exc: object, _tb: object) -> bool:
            if exc_type is None:
                raise PWTimeout("navigation timed out")
            return False

    page = MagicMock()
    page.expect_navigation.return_value = _TimeoutNav()
    page.wait_for_load_state.side_effect = PWTimeout("load state timed out")
    monkeypatch.setattr(submitter, "_first_present", lambda _page, _selectors: "#bottom_Submit")

    submitter._click_submit(page)

    assert page.click.call_count == 1


def test_click_submit_raises_clear_error_when_click_itself_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """若 page.click 自身超时，应给出可操作错误且不尝试二次点击。"""

    class _OkNav:
        def __enter__(self) -> _OkNav:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    page = MagicMock()
    page.expect_navigation.return_value = _OkNav()
    page.click.side_effect = PWTimeout("click timed out")
    monkeypatch.setattr(submitter, "_first_present", lambda _page, _selectors: "#bottom_Submit")

    with pytest.raises(BbSyncError, match="点击提交按钮超时"):
        submitter._click_submit(page)

    assert page.click.call_count == 1
    page.wait_for_load_state.assert_not_called()


def test_click_submit_propagates_target_closed_from_wait_for_load_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """expect_navigation 超时后等待页面稳定时遇到浏览器断开，必须向上传播。"""

    class _TimeoutNav:
        def __enter__(self) -> _TimeoutNav:
            return self

        def __exit__(self, exc_type: object, _exc: object, _tb: object) -> bool:
            if exc_type is None:
                raise PWTimeout("navigation timed out")
            return False

    error = _fake_target_closed()
    page = MagicMock()
    page.expect_navigation.return_value = _TimeoutNav()
    page.wait_for_load_state.side_effect = error
    monkeypatch.setattr(submitter, "_first_present", lambda _page, _selectors: "#bottom_Submit")

    with pytest.raises(Exception) as excinfo:
        submitter._click_submit(page)

    assert excinfo.value is error
    assert page.click.call_count == 1


# ---------------------------------------------------------------- P1: listContent.jsp 防环遍历


def _list_url(cid: str, extra: str = "") -> str:
    return (
        f"https://bb.cuhk.edu.cn/webapps/blackboard/content/listContent.jsp?content_id={cid}{extra}"
    )


def test_walk_content_tree_guards_cycles_by_url_and_content_id_and_skips_menu_ids() -> None:
    """共享遍历应拦截 URL 环、不同查询参数的同 content_id 环、顶层菜单与超深节点。"""
    url_root = _list_url("_10_1")
    url_child = _list_url("_20_1")
    url_root_variant = _list_url("_10_1", "&mode=reset")  # 同 content_id 成环
    url_menu_sibling = _list_url("_2_1")
    url_grandchild = _list_url("_30_1")
    url_too_deep = _list_url("_40_1")

    tree: dict[str, list[list[str]]] = {
        url_root: [
            [url_menu_sibling, "Other Menu"],
            [url_child, "Subfolder"],
            [url_child, "Duplicate Subfolder"],
        ],
        url_child: [
            [url_root, "Back Exact"],
            [url_root_variant, "Back Variant"],
            [url_grandchild, "Nested"],
        ],
        url_grandchild: [
            [url_too_deep, "Too Deep"],
        ],
        url_too_deep: [],
    }
    visited_order: list[tuple[str, str]] = []

    class _FakePage:
        def __init__(self) -> None:
            self.url = ""

        def goto(self, url: str, **_kwargs: object) -> object:
            self.url = url

            class _Resp:
                status = 200

            return _Resp()

        def eval_on_selector_all(self, selector: str, _script: str = "") -> list[list[str]]:
            if "listContent.jsp" in selector:
                return tree.get(self.url, [])
            return []

    visited: set[str] = set()
    scraper.walk_content_tree(
        _FakePage(),  # type: ignore[arg-type]
        url_root,
        "Assignments",
        1,
        3,
        visited,
        lambda p, area: visited_order.append((p.url, area)),
        menu_ids={"_1_1", "_2_1"},
    )

    assert visited_order == [
        (url_root, "Assignments"),
        (url_child, "Assignments / Subfolder"),
        (url_grandchild, "Assignments / Subfolder / Nested"),
    ]
    assert url_menu_sibling not in visited
    assert url_root_variant not in visited
    assert url_too_deep not in visited


def test_walk_content_tree_propagates_auth_error_and_target_closed() -> None:
    """共享遍历必须向上传播 AuthError 与 TargetClosedError，跳过 4xx 与超时。"""
    target_closed = _fake_target_closed()

    class _AuthPage:
        url = "https://bb.cuhk.edu.cn/webapps/login/"

        def goto(self, _url: str, **_kwargs: object) -> None:
            return None

    with pytest.raises(AuthError):
        scraper.walk_content_tree(
            _AuthPage(),  # type: ignore[arg-type]
            _list_url("_10_1"),
            "Area",
            1,
            2,
            set(),
            lambda _p, _a: None,
            check_page=status._check_login,
            ignore_goto_errors=True,
        )

    class _ClosedPage:
        def goto(self, _url: str, **_kwargs: object) -> None:
            raise target_closed

    with pytest.raises(Exception) as excinfo:
        scraper.walk_content_tree(
            _ClosedPage(),  # type: ignore[arg-type]
            _list_url("_11_1"),
            "Area",
            1,
            2,
            set(),
            lambda _p, _a: None,
            ignore_goto_errors=True,
        )
    assert excinfo.value is target_closed

    seen_pages: list[str] = []

    class _NotFoundPage:
        def goto(self, _url: str, **_kwargs: object) -> object:
            class _Resp:
                status = 404

            return _Resp()

    scraper.walk_content_tree(
        _NotFoundPage(),  # type: ignore[arg-type]
        _list_url("_12_1"),
        "Area",
        1,
        2,
        set(),
        lambda _p, area: seen_pages.append(area),
    )
    assert seen_pages == []


def test_status_collect_area_links_handles_cyclic_subfolders() -> None:
    """status._collect_area_links 经由共享遍历时能防环且不漏子目录里的作业入口。"""
    url_a = _list_url("_100_1")
    url_b = _list_url("_200_1")
    url_a_loop = _list_url("_100_1", "&from=child")

    class _CycleStatusPage:
        def __init__(self) -> None:
            self.url = ""
            self.goto_count = 0

        def goto(self, url: str, **_kwargs: object) -> object:
            self.url = url
            self.goto_count += 1

            class _Resp:
                status = 200

            return _Resp()

        def wait_for_timeout(self, _ms: int) -> None:
            return None

        def eval_on_selector_all(self, selector: str, _script: str = "") -> list[dict[str, str]]:
            if "uploadAssignment" in selector:
                if self.url == url_b:
                    return [
                        {
                            "href": (
                                "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment"
                                "?course_id=_1_1&content_id=_999_1"
                            ),
                            "text": "Homework 2",
                            "title": "",
                        }
                    ]
                return []
            if "listContent.jsp" in selector:
                if self.url == url_a:
                    return [{"href": url_b, "text": "HW Folder", "title": ""}]
                if self.url == url_b:
                    return [{"href": url_a_loop, "text": "Back", "title": ""}]
            return []

    page = _CycleStatusPage()
    links: list = []
    status._collect_area_links(
        page,  # type: ignore[arg-type]
        url_a,
        1,
        4,
        set(),
        links,
        set(),
        menu_ids={"_1_1"},
    )

    assert page.goto_count == 2
    assert [link.content_id for link in links] == ["_999_1"]


# ---------------------------------------------------------------- P1: course 命令与 service


def test_course_module_cleanup_and_help() -> None:
    """course 命令模块应移除旧 register 与无用 SUBCOMMAND，保留准确 HELP。"""
    from bb_sync.commands import course as course_cmd

    assert not hasattr(course_cmd, "register")
    assert not hasattr(course_cmd, "SUBCOMMAND")
    assert isinstance(course_cmd.HELP, str)
    assert "course list" in course_cmd.HELP
    assert "--headed" in course_cmd.HELP


def test_course_list_help_shows_headed_option(cli) -> None:
    """``bb-sync course list --help`` 应暴露 ``--headed`` 选项。"""
    result = cli(["course", "list", "--help"])
    assert result.exit_code == 0
    assert "--headed" in result.stdout


def test_course_list_uses_course_list_options_and_forwards_headed(
    cli, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``course list`` 不再伪造 SyncOptions，而是传递轻量 CourseListOptions 与 --headed。"""
    config_file.write_text("course_dirs:\n  CSC5010: Custom_AI\n", encoding="utf-8")
    captured: dict[str, object] = {}

    def _fake_list_courses(options: object) -> list[Course]:
        captured["options"] = options
        return [Course(bb_id="_1_1", title="CSC5010 Artificial Intelligence", slug="Custom_AI")]

    monkeypatch.setattr(service, "list_courses", _fake_list_courses)
    result = cli(
        [
            "--json",
            "course",
            "list",
            "--course",
            "CSC5010",
            "--headed",
            "--keep-open",
        ]
    )

    assert result.exit_code == 0
    options = captured["options"]
    assert isinstance(options, service.CourseListOptions)
    assert not isinstance(options, service.SyncOptions)
    assert options.courses == ["CSC5010"]
    assert options.course_dirs == {"CSC5010": "Custom_AI"}
    assert options.headed is True
    assert options.keep_open is True
    payload = json.loads(result.stdout)
    assert payload == [
        {
            "id": "_1_1",
            "code": "CSC5010",
            "title": "CSC5010 Artificial Intelligence",
            "folder": "Custom_AI",
        }
    ]


def test_service_list_courses_accepts_course_list_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """service.list_courses 使用 CourseListOptions，正确透传 headed/keep_open 并计算 slug。"""
    calls: dict[str, object] = {}

    class _NullCtx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_exc: object) -> bool:
            return False

    class _ConnectCtx:
        def __enter__(self) -> tuple[object, object, object]:
            return (object(), object(), object())

        def __exit__(self, *_exc: object) -> bool:
            return False

    def _fake_session(_console: object, *, headed: bool = False, keep_open: bool = False):
        calls["session"] = (headed, keep_open)
        return _NullCtx()

    def _fake_login(_page: object, _console: object, *, headed: bool = False) -> None:
        calls["login_headed"] = headed

    def _fake_scrape(_page: object, include: object, _console: object) -> list[Course]:
        calls["include"] = include
        return [Course(bb_id="_1_1", title="CSC5010 Artificial Intelligence")]

    monkeypatch.setattr(service.launcher, "browser_session", _fake_session)
    monkeypatch.setattr(service, "sync_playwright", lambda: _NullCtx())
    monkeypatch.setattr(service.launcher, "connect", lambda *_args, **_kwargs: _ConnectCtx())
    monkeypatch.setattr(service, "ensure_login", _fake_login)
    monkeypatch.setattr(service.scraper, "scrape_courses", _fake_scrape)

    courses = service.list_courses(
        service.CourseListOptions(
            console=Console(quiet=True),
            courses=["CSC5010"],
            course_dirs={"CSC5010": "My_AI"},
            headed=True,
            keep_open=True,
        )
    )

    assert calls == {
        "session": (True, True),
        "login_headed": True,
        "include": ["CSC5010"],
    }
    assert len(courses) == 1
    assert courses[0].slug == "My_AI"


# ---------------------------------------------------------------- P2: announcements 模块拆分


def test_announcements_pure_parsing_grouping_and_markdown(tmp_path: Path) -> None:
    """announcements 模块独立完成日期提取、待办解析、课程分发与 Markdown 渲染。"""
    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")

    assert announcements.parse_due_date("Due 11/05/26") == date(2026, 11, 5)
    assert announcements.parse_announcement_date(
        "Exam on 18 December 2026", reference=date(2026, 11, 1)
    ) == date(2026, 12, 18)
    assert announcements.parse_announcement_date("12 月 3 日测验", reference=date(2026, 11, 1)) == (
        date(2026, 12, 3)
    )

    entries = [
        {
            "title": "Midterm Exam Schedule",
            "posted_on": "Posted on: October 1, 2026",
            "body_markdown": "Date: October 20, 2026\n- Homework 3 Deadline: October 25, 2026",
            "posted_by": "Posted by: TA",
            "posted_to": "CSC5010: Artificial Intelligence",
        },
        {
            "title": "Campus Notice",
            "posted_on": "Posted on: October 1, 2026",
            "body_markdown": "Library hours updated.",
            "posted_to": "Institution",
        },
    ]

    grouped = announcements.group_announcement_entries(entries, [course])
    assert len(grouped[course.bb_id]) == 1

    due_items = announcements.parse_announcement_due_items(
        grouped[course.bb_id], course, today=date(2026, 10, 15)
    )
    assert [(item.kind, item.title, item.due_date) for item in due_items] == [
        ("exam", "Midterm Exam Schedule", date(2026, 10, 20)),
        ("assignment", "Homework 3", date(2026, 10, 25)),
    ]

    markdown = announcements.build_announcements_markdown(course.title, grouped[course.bb_id])
    assert markdown.startswith(f"# {course.title} — 公告\n")
    assert "## Midterm Exam Schedule" in markdown
    assert "> Posted on: October 1, 2026" in markdown

    written = announcements.write_announcements(
        course, tmp_path / "CSC5010", grouped[course.bb_id], False, Console(quiet=True)
    )
    assert written == 1
    assert (tmp_path / "CSC5010" / "announcements.md").read_text(encoding="utf-8") == markdown


def test_scraper_reexports_announcements_symbols() -> None:
    """scraper 保留向后兼容的 re-export，直接指向 announcements 中的实现。"""
    for name in (
        "build_announcements_markdown",
        "group_announcement_entries",
        "parse_announcement_date",
        "parse_announcement_due_items",
        "parse_due_date",
        "write_announcements",
    ):
        assert getattr(scraper, name) is getattr(announcements, name)


def test_import_announcements_does_not_load_playwright(tmp_path: Path) -> None:
    """子进程验证：导入 bb_sync.blackboard.announcements 不加载 playwright。"""
    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import sys\n"
        "import bb_sync.blackboard.announcements\n"
        "loaded = sorted({m.split('.')[0] for m in sys.modules} & {'playwright'})\n"
        "print(','.join(loaded))\n"
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src) + (os.pathsep + existing if existing else "")
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
