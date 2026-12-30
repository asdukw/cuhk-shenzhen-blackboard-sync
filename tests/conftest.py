"""pytest 公共装置：把 CLI 跑在进程内、隔离配置目录、杜绝真实网络/浏览器。

关键约束——测试**永不**触网、**永不**碰用户真实钥匙串：

- ``BB_SYNC_HOME`` 指向临时目录，避免污染 ``~/.bb-sync``
- CWD 切到临时目录，避免读到仓库里的 ``config.yaml``
- ``keyring`` 换成内存假后端，凭据读写不落真钥匙串
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from click.testing import CliRunner, Result

if TYPE_CHECKING:
    from bb_sync.blackboard.models import ContentEntry, Course, DueItem


@dataclass
class CliResult:
    """CLI 调用结果：退出码/stderr 已按 ``main()`` 语义归一。

    ``exit_code`` 与 ``stderr`` 就是真实 ``bb-sync`` 进程会呈现的值；
    ``raw`` 保留原始 Click 结果以备需要 ``output`` 等字段时使用。
    """

    exit_code: int
    stdout: str
    stderr: str
    exception: BaseException | None
    raw: Result

    @property
    def output(self) -> str:
        return self.raw.output

    def json(self) -> Any:
        """解析 ``--json`` 的 stdout（顺便断言其纯净可解析）。"""
        import json

        return json.loads(self.stdout)


@pytest.fixture
def runner() -> CliRunner:
    """Click 的进程内测试驱动。

    Click ≥8.5 移除了 ``mix_stderr``：``result.stdout`` / ``result.stderr``
    已天然分离，``result.output`` 才是混合流。
    """
    return CliRunner()


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """**自动生效**的隔离：``BB_SYNC_HOME`` 与 CWD 都指向临时目录。

    必须是 autouse——只要有一个用例忘了隔离，就会读到仓库里真实的 ``config.yaml``
    并把它写坏。``paths.BB_SYNC_HOME`` 在 import 时固化了取值，所以直接改写模块
    属性（而非只设环境变量）。
    """
    import bb_sync.paths as paths

    home = tmp_path / ".bb-sync"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BB_SYNC_HOME", str(home))
    monkeypatch.setattr(paths, "BB_SYNC_HOME", home)
    monkeypatch.chdir(tmp_path)
    # 清掉可能干扰配置分层的环境变量（保留夹具，避免误伤）
    for key in list(os.environ):
        if key.startswith("BB_SYNC_"):
            monkeypatch.delenv(key, raising=False)
    # 默认关闭自动更新检查：测试不能触网；需要验证提示的用例可显式删掉该变量。
    monkeypatch.setenv("BB_SYNC_NO_UPDATE_CHECK", "1")

    # 浏览器 profile / 运行状态都在 BB_SYNC_HOME 下，显式对齐模块常量，
    # 避免测试探测或写到真实实例的 profile。
    from bb_sync.browser import launcher

    monkeypatch.setattr(launcher, "PROFILE_ROOT", home / ".browser-profile")
    monkeypatch.setattr(launcher, "STATE_FILE", home / ".browser-profile" / "session.json")
    monkeypatch.setattr(launcher, "BROWSER_LOG", home / "browser.log")
    yield tmp_path


@pytest.fixture
def isolated_home(isolated_env: Path) -> Path:
    """``isolated_env`` 的显式别名（供用例声明依赖，语义更清楚）。"""
    return isolated_env


@pytest.fixture
def config_file(isolated_env: Path) -> Path:
    """本用例实际生效的配置文件路径（``$BB_SYNC_HOME/config.yaml``）。"""
    return isolated_env / ".bb-sync" / "config.yaml"


@pytest.fixture(autouse=True)
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """内存版钥匙串：任何测试都不得读写真实系统凭据。"""
    store: dict[str, str] = {}

    def get_password(service: str, account: str) -> str | None:
        return store.get(f"{service}:{account}")

    def set_password(service: str, account: str, value: str) -> None:
        store[f"{service}:{account}"] = value

    def delete_password(service: str, account: str) -> None:
        if f"{service}:{account}" not in store:
            import keyring.errors

            raise keyring.errors.PasswordDeleteError("not found")
        del store[f"{service}:{account}"]

    monkeypatch.setattr("keyring.get_password", get_password)
    monkeypatch.setattr("keyring.set_password", set_password)
    monkeypatch.setattr("keyring.delete_password", delete_password)
    monkeypatch.setattr("keyring.get_keyring", lambda: "memory-keyring")
    yield store


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch):
    """把 CLI 跑在进程内，并复刻 :func:`bb_sync.cli.main` 的错误渲染与退出码。

    直接 ``CliRunner.invoke(_build_cli())`` 会绕过 ``main()`` 的异常兜底，导致
    两个后果，都会让测试失真：

    1. ``BbSyncError`` 被 Click 直接抛出，**stderr 是空的**（真实二进制会打印
       ``✗ 消息`` 与 ``→ 提示``）；
    2. 拿到的 ``exit_code`` 是异常的属性（如 ``1``），而不是 ``main()`` 里
       ``raise SystemExit(exc.exit_code)`` 的语义码。

    因此这里在 invoke 之后做一次与 ``main()`` 等价的收尾：按异常类型渲染 stderr、
    计算进程级退出码，再包成 :class:`CliResult` 返回——``exit_code`` / ``stderr``
    断言即等价于断言真实 ``bb-sync`` 的 ``$?`` 与 stderr。
    """
    from bb_sync.cli import _build_cli, _clickish_exception
    from bb_sync.core.errors import BbSyncError

    runner = CliRunner()

    def invoke(args: list[str]) -> CliResult:
        result = runner.invoke(_build_cli(), args, catch_exceptions=True)
        exc = result.exception
        code = result.exit_code
        stderr = result.stderr
        rendered: list[str] = []

        if isinstance(exc, BbSyncError):
            code = int(exc.exit_code)
            rendered.append(f"✗ {exc.message}")
            if exc.hint:
                rendered.append(f"  → {exc.hint}")
        elif isinstance(exc, SystemExit):
            code = int(exc.code or 0)
        elif exc is not None and _clickish_exception(exc):
            code = int(getattr(exc, "exit_code", 2))
            if not stderr:
                rendered.append(str(exc))
        else:
            import typer

            if isinstance(exc, typer.Exit):
                code = exc.exit_code

        if rendered:
            stderr = stderr + "\n".join(rendered) + "\n"
        return CliResult(
            exit_code=code,
            stdout=result.stdout,
            stderr=stderr,
            exception=exc,
            raw=result,
        )

    return invoke


# 待办同步的模拟课程、作业与历史清单


def file_snapshot(path: Path) -> tuple[bytes, int]:
    """同时核对内容和修改时间，防止相同内容被静默重写。"""
    return path.read_bytes(), path.stat().st_mtime_ns


def raise_timeout(*args):
    raise TimeoutError("模拟超时")


def sample_task(course: Course, title: str) -> DueItem:
    from bb_sync.blackboard.models import DueItem

    return DueItem(course.bb_id, course.code, course.title, title, date(2030, 4, 1))


def native_assignment(course: Course, n: int = 1, title: str = "Assignment 1") -> ContentEntry:
    from bb_sync.blackboard.models import ContentEntry

    return ContentEntry(
        course.bb_id, f"_{n}0_1", title, "", "", href="/webapps/assignment/uploadAssignment"
    )


def paper_entry(course):
    from bb_sync.blackboard.models import ContentEntry

    return ContentEntry(
        course_id=course.bb_id,
        content_id="_765_1",
        title=f"{course.code}期末论文提交入口",
        body_text=(
            "各门课分别提交一篇论文。\n纸质版提交时间为2026年12月10-11日课堂上。"
            "请在提交纸质版前上传电子版。字数不低于2000字。"
        ),
        icon_alt="Veriguide Assignment",
        source_url=f"https://bb.cuhk.edu.cn/webapps/blackboard/content/listContent.jsp?course_id={course.bb_id}&content_id=_15_1",
        href="https://bb.cuhk.edu.cn/webapps/blackboard/content/contentWrapper.jsp",
    )


@pytest.fixture
def courses(monkeypatch, config_file: Path, tmp_path: Path) -> list[Course]:
    """默认两门课均无任务，测试按需覆盖对应来源。"""
    from bb_sync.blackboard import columns as column_api
    from bb_sync.blackboard.models import ContentScan, Course
    from bb_sync.core import service
    from bb_sync.core.errors import NetworkError

    config_file.write_text("root: .\ninclude: all\n", encoding="utf-8")
    monkeypatch.setattr("bb_sync.core.skill.default_skills_dir", lambda: tmp_path / "skills")
    catalog = [Course("_1_1", "CSC5010"), Course("_2_1", "CEC5000")]
    ctx = SimpleNamespace(browser=None, request=None)
    monkeypatch.setattr(service.launcher, "browser_session", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(service.launcher, "connect", lambda *a: nullcontext((None, ctx, Mock())))
    monkeypatch.setattr(service, "sync_playwright", nullcontext)
    monkeypatch.setattr(service, "ensure_login", lambda *a, **kw: None)
    monkeypatch.setattr(service.content, "scan_content_tree", lambda *a, **kw: ContentScan(pages=1))
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [])
    monkeypatch.setattr(
        column_api, "read_columns", Mock(side_effect=NetworkError("评分列接口不可用"))
    )
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", lambda page: [])
    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda *a: [])

    def selected(page, include, console):
        if include == "all":
            return catalog
        return [c for c in catalog if c.code in {code.upper() for code in include}]

    monkeypatch.setattr(service.scraper, "scrape_courses", selected)
    return catalog


@pytest.fixture
def previous(courses, tmp_path: Path) -> Path:
    """已勾选且包含手写笔记的旧清单。"""
    from bb_sync.core import due

    path = tmp_path / "due.md"
    due.write_due_markdown(path, courses, [sample_task(courses[1], "期末论文")])
    text = path.read_text(encoding="utf-8").replace("- [ ]", "- [x]")
    path.write_text(text + "\n## 手写笔记\n保留纸质版。\n", encoding="utf-8")
    return path


@pytest.fixture
def native_deadlines(courses, monkeypatch):
    """仅第一门课有原生作业。日期来自 My Grades，具体时刻须从评分列或详情取得。"""
    from datetime import datetime, timedelta, timezone

    from bb_sync.blackboard import columns as column_api
    from bb_sync.blackboard.columns import GradeColumn
    from bb_sync.blackboard.models import ContentScan, DeadlineEvidence
    from bb_sync.core import service

    course = courses[0]
    local = datetime(2026, 12, 27, 23, 59, tzinfo=timezone(timedelta(hours=8)))
    column = GradeColumn("_50_1", "_10_1", local, "2026-12-27T15:59:00.000Z")
    grade = DeadlineEvidence("grades", local.date(), "Due: Dec 27, 2026")
    detail = DeadlineEvidence("detail", local.date(), "Dec 27, 2026 11:59 PM", "23:59")
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(
            entries=[native_assignment(c)] if c == course else [], pages=1
        ),
    )
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: [("Assignment 1", grade)] if c == course else [],
    )
    columns = Mock(return_value=[column])
    details = Mock(return_value=detail)
    monkeypatch.setattr(column_api, "read_columns", columns)
    monkeypatch.setattr(service.deadlines, "read_detail_deadline", details)
    return columns, details


@pytest.fixture
def fixed_scan_day(monkeypatch):
    """公告发布、截止和清单更新均以同一天为参考。"""
    from bb_sync.blackboard import announcement_tasks, content_text
    from bb_sync.core import due_history, due_history_content, due_markdown, sync_output

    class ScanDay(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 25)

    for module in (announcement_tasks, content_text, sync_output):
        monkeypatch.setattr(module, "date", ScanDay)
    for module in (due_history, due_history_content, due_markdown):
        monkeypatch.setattr(module, "date", ScanDay)
