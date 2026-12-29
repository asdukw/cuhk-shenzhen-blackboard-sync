"""显式运行的离线浏览器验收，默认 pytest 不收集。

在仓库根目录执行 uv run --no-sync pytest tests/offline_due_pages.py -v。
使用已安装的 Chrome / Edge 和一次性配置，页面仅由内存路由提供。
断言描述期望的安全行为，当前漏项会直接报错，便于修复前后运行同一组用例。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from time import monotonic

import pytest
from playwright.sync_api import Browser, Page, Route, sync_playwright

from bb_sync.blackboard import gradebook, scraper
from bb_sync.blackboard.content import scan_content_tree
from bb_sync.blackboard.deadlines import read_grade_deadlines
from bb_sync.blackboard.models import _PORTAL_COURSES, BASE, Course
from bb_sync.blackboard.retry import TransientReadError
from bb_sync.blackboard.scraper import scrape_courses, scrape_due_items
from bb_sync.blackboard.status import GRADEBOOK_PATH
from bb_sync.browser.launcher import detect_browser
from bb_sync.core import service
from bb_sync.core.output import Console
from conftest import CliResult, file_snapshot

_HOME = f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id=_1_1"
_HTML = Path(__file__).with_name("fixtures").joinpath("due_async.html").read_text(encoding="utf-8")
_TITLES = ["Homework 1", "Homework 2"]
_NOTE = "离线手写笔记，保留这行"
_Pages = dict[str, str | Callable[[], str]]
_Invoke = Callable[[list[str]], CliResult]


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    installed = detect_browser()
    if not installed:
        pytest.fail("本组离线页面测试需要本机已安装 Chrome 或 Edge")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=installed.path,
            headless=True,
            args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def pages() -> _Pages:
    return {}


@pytest.fixture
def page(browser: Browser, pages: _Pages) -> Iterator[Page]:
    # 保留生产代码的导航和 URL 校验，未声明的请求一律拦截并使测试失败。
    errors: list[str] = []

    def serve(route: Route) -> None:
        request = route.request
        if request.method == "GET" and request.resource_type == "document" and request.url in pages:
            source = pages[request.url]
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=source() if callable(source) else source,
            )
        else:
            errors.append(request.url)
            route.abort()

    with browser.new_context(offline=True, service_workers="block") as context:
        context.route("**/*", serve)
        p = context.new_page()
        p.on("pageerror", lambda exc: errors.append(str(exc)))
        yield p
    assert not errors, errors


@pytest.fixture
def course_page(courses: list[Course], page: Page, monkeypatch: pytest.MonkeyPatch) -> Page:
    courses[:] = [Course("_1_1", "TST1001")]
    monkeypatch.setattr(service.launcher, "open_page", lambda *a, **kw: nullcontext(page))
    return page


@pytest.fixture
def scan(
    cli: _Invoke, course_page: Page, pages: _Pages, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable:
    # 复用 CLI 离线隔离，只恢复真实 To Do。其余来源为空，避免它们补回漏抓的任务。
    monkeypatch.setattr(scraper, "scrape_due_items", scrape_due_items)

    def invoke(case: str, command: str = "due") -> dict:
        pages[_HOME] = _HTML.replace("__CASE__", case)
        result = cli(["--json", command, "--root", str(tmp_path)])
        assert result.exit_code == 0, (result.stderr, result.exception)
        data = result.json()
        assert data["courses"] == ["TST1001"]
        [coverage] = data["due_coverage"]
        assert coverage["announcement_ok"] and coverage["content_ok"] and coverage["grades_ok"]
        assert course_page.locator("body").get_attribute("data-scenario") == case
        return data

    return invoke


def _seed(scan: Callable, path: Path, *, single: bool = False) -> tuple[bytes, int]:
    data = scan("missing" if single else "visible")
    assert data["due_file_status"] == "written"
    assert sorted(item["title"] for item in data["items"]) == (_TITLES[:1] if single else _TITLES)
    assert all(item["sources"] == ["todo"] for item in data["items"])
    text = path.read_text(encoding="utf-8")
    [first] = [
        line for line in text.splitlines() if line.startswith("- [ ]") and "Homework 1" in line
    ]
    text = text.replace(first, first.replace("[ ]", "[x]", 1))
    path.write_text(text + "\n" + _NOTE + "\n", encoding="utf-8")
    return file_snapshot(path)


def _final_dom(page: Page, case: str) -> list[str]:
    # 先保存扫描输出，再等模拟页面自己加载完成，独立确认最终 DOM。
    if case in {"declared", "late-count", "late-group", "early-empty", "first-empty", "busy"}:
        page.locator('body[data-finished="true"]').wait_for(state="attached", timeout=5000)
    if case in {"lazy", "uncounted"} and not page.locator("#future a").count():
        # 阳性对照：页面确实能通过普通点击补出第二项。不会改变已经返回的扫描结果。
        page.get_by_role("button", name="Future", exact=False).click(timeout=2000)
        page.locator("#future a").wait_for(timeout=2000)
    if case in {"blocked", "covered"}:
        assert page.locator("dialog:modal").is_visible()
    if case in {"hidden", "covered", "uncounted-hidden"}:
        assert page.locator("#future a").is_hidden()
    return sorted(page.locator("#dueView a").all_text_contents())


@pytest.mark.parametrize(
    "case",
    [
        "visible",
        "zero-group",
        "hidden",
        "uncounted-hidden",
        "covered",
        "declared",
        "busy",
        "lazy",
        "closed-modal",
        "hover-change",
        "delayed-change",
        "blocked",
        "stuck",
        "late-count",
        "late-group",
        "early-empty",
        "first-empty",
        "missing",
        "empty",
    ],
)
@pytest.mark.parametrize("command", ["due", "run"])
def test_todo_page(
    case: str, command: str, scan: Callable, page: Page, tmp_path: Path, record_property: Callable
) -> None:
    path = tmp_path / "due.md"
    prior = None if case in {"empty", "first-empty"} else _seed(scan, path)
    started = monotonic()
    data = scan(case, command)
    elapsed = monotonic() - started
    clicks = int(page.locator("body").get_attribute("data-clicks") or "0")
    state = data["due_file_status"]
    [coverage] = data["due_coverage"]
    titles = sorted(i["title"] for i in data["items" if command == "due" else "due_items"])
    snapshot = file_snapshot(path) if path.exists() else None
    text = snapshot[0].decode("utf-8") if snapshot else ""
    final = _final_dom(page, case)
    partial = case in {"stuck", "blocked", "missing", "hover-change", "delayed-change"}
    expand = case in {"lazy", "closed-modal"}
    expected = [] if case == "empty" else _TITLES
    assert final == (_TITLES[:1] if partial else expected), "模拟页自身未达到预期终态"
    checked = any(line.startswith("- [x]") and "Homework 1" in line for line in text.splitlines())
    pending = any(line.startswith("- [ ]") and "Homework 2" in line for line in text.splitlines())
    observed = dict(
        case=case,
        command=command,
        titles=titles,
        final=final,
        status=state,
        complete=data["due_complete"],
        todo_ok=coverage["todo_ok"],
        retries=coverage["page_retries"],
        clicks=clicks,
        seconds=round(elapsed, 2),
        preserved=snapshot == prior,
        checked=checked,
        pending=pending,
        note=_NOTE in text,
        congratulations="Congratulations" in text,
    )
    record_property("observation", json.dumps(observed, ensure_ascii=False))
    if prior:
        assert _NOTE in text, observed
    if not expand:
        assert clicks == 0, observed
    if expand and not data["due_complete"]:
        assert snapshot == prior and state == "skipped_incomplete", observed
    if partial:
        assert not data["due_complete"] and state == "skipped_incomplete", observed
        assert snapshot == prior and titles == _TITLES[:1], observed
        assert "Congratulations" not in text
    else:
        assert data["due_complete"] and coverage["todo_ok"], observed
        assert state in {"written", "unchanged"} and titles == expected, observed
        if expand:
            assert clicks == 1, observed
        if prior:
            assert checked and pending and "Congratulations" not in text, observed
        elif case == "empty":
            assert "Congratulations" in text, observed
        else:
            assert pending and "Congratulations" not in text, observed


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("seeded", [False, True], ids=["first", "previous"])
def test_todo_uncounted_group(
    command: str, seeded: bool, scan: Callable, page: Page, tmp_path: Path
) -> None:
    """首组行数完全匹配。即使旧清单从未见过第二项，也要发现空折叠组未核实。"""
    path = tmp_path / "due.md"
    prior = _seed(scan, path, single=True) if seeded else None
    data = scan("uncounted", command)
    [coverage] = data["due_coverage"]
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert not coverage["todo_ok"] and coverage["page_retries"] == 1
    assert "分组" in coverage["todo_error"]
    preview = data["items" if command == "due" else "due_items"]
    assert [item["title"] for item in preview] == _TITLES[:1]
    assert (file_snapshot(path) if path.exists() else None) == prior
    assert page.locator("body").get_attribute("data-clicks") == "0"
    assert _final_dom(page, "uncounted") == _TITLES
    assert page.locator("body").get_attribute("data-clicks") == "1"


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("change", ["clock", "duplicate", "reschedule"])
def test_todo_recheck_preserves_first_read(
    scan: Callable, cli: _Invoke, pages: _Pages, tmp_path: Path, command: str, change: str
):
    """同一课程只重新导航一次。找回旧任务时不能用不完整的新任务覆盖清单。"""
    path = tmp_path / "due.md"
    assert scan("missing")["due_file_status"] == "written"
    before = file_snapshot(path)
    visits = 0

    def home() -> str:
        nonlocal visits
        visits += 1
        dates = ["26/2098 23:59:59"]
        if change == "duplicate":
            dates = ["26/2098", "27/2098" if visits == 1 else "26/2098"]
        elif visits > 1:
            dates = ["26/2098" if change == "clock" else "27/2098"]
        rows = [("Lab", day) for day in dates]
        if visits > 1:
            rows.insert(0, ("Homework 1", "15/2098"))
        body = "".join(
            f'<li><a>{title}</a><span class="due">Due 04/{day}</span></li>' for title, day in rows
        )
        return (
            '<ul id="pastDueView"><li class="noItems">No past due</li></ul>'
            f'<ul id="dueView">{body}</ul>'
        )

    pages[_HOME] = home
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [coverage] = data["due_coverage"]
    assert visits == 2 and coverage["page_retries"] == 1
    items = data["items" if command == "due" else "due_items"]
    if change == "reschedule":
        assert coverage["todo_ok"] and data["due_complete"] and data["due_file_status"] == "written"
        assert [(i["title"], i["due_date"]) for i in items] == [
            ("Homework 1", "2098-04-15"),
            ("Lab", "2098-04-27"),
        ]
        assert not items[1]["due_time"]
    else:
        assert not coverage["todo_ok"] and not data["due_complete"]
        assert data["due_file_status"] == "skipped_incomplete" and file_snapshot(path) == before
        assert all(i["title"] == "Lab" for i in items)
        if change == "clock":
            assert [i["due_time"] for i in items] == ["23:59:59"]
        else:
            assert [i["due_date"] for i in items] == ["2098-04-26", "2098-04-27"]


@pytest.mark.parametrize("hint", ["text", "aria"])
def test_missing_marker_cannot_hide_partial_group(page: Page, pages: _Pages, hint: str):
    """实际仅加载一行，组标题或无障碍名称却指出应有两行。"""
    change = (
        "b.firstChild.textContent = 'Future (2)'"
        if hint == "text"
        else "b.setAttribute('aria-label', 'Future (2)')"
    )
    pages[_HOME] = _HTML.replace("__CASE__", "uncounted-hidden").replace(
        "</body>",
        "<script>const b = document.querySelector('[aria-controls=future]');"
        + change
        + "</script></body>",
    )
    with pytest.raises(scraper.IncompleteDueError, match="分组"):
        scrape_due_items(page, Course("_1_1", "TST1001"), Console(quiet=True))
    assert page.locator("body").get_attribute("data-clicks") == "0"


# 对照同一结构下的正常页面与晚到数据，防止把测试页选择器写错当成漏抓。


def _insert_later(target: str, html: str, delay: int = 1900) -> str:
    return f"""<script>
    setTimeout(() => {{
        document.querySelector({json.dumps(target)}).innerHTML = {json.dumps(html)};
        document.body.dataset.finished = 'true';
    }}, {delay});
    </script>"""


@pytest.mark.parametrize("late", [False, True], ids=["ready", "late"])
def test_course_discovery(page: Page, pages: _Pages, late: bool, record_property: Callable) -> None:
    first = f'<a href="{_HOME}">TST1001</a>'
    second = f'<a href="{_HOME.replace("_1_1", "_2_1")}">TST1002</a>'
    pages[_PORTAL_COURSES] = first + (
        '<div id="next"></div>' + _insert_later("#next", second) if late else second
    )
    started = monotonic()
    found = scraper.scrape_courses(page, "all", Console(quiet=True))
    elapsed = monotonic() - started
    page.get_by_text("TST1002").wait_for(timeout=5000)
    codes = [course.code for course in found]
    final = page.locator("a").all_text_contents()
    assert final == ["TST1001", "TST1002"]
    record_property(
        "observation",
        json.dumps(
            dict(
                case="courses-" + ("late" if late else "ready"),
                titles=codes,
                final=final,
                seconds=round(elapsed, 2),
            )
        ),
    )
    assert codes == final


@pytest.mark.parametrize("delay", [280, 1220])
def test_course_disappears_before_portal_settles(page: Page, pages: _Pages, delay: int):
    second = _HOME.replace("_1_1", "_2_1")
    pages[_PORTAL_COURSES] = f"""
        <a href="{_HOME}">TST1001</a><a id="lost" href="{second}">TST1002</a>
        <script>setTimeout(() => document.querySelector('#lost').remove(), {delay});</script>"""
    with pytest.raises(TransientReadError, match="课程列表"):
        scraper.scrape_courses(page, "all", Console(quiet=True))
    assert page.locator("a").all_text_contents() == ["TST1001"]


def test_portal_waits_for_busy_module_before_first_link(page: Page, pages: _Pages):
    """导航栏已有一门课，课程模块在首屏稳定后才渲染全部课程。"""
    first = f'<a href="{_HOME}">TST1001</a>'
    second = f'<a href="{_HOME.replace("_1_1", "_2_1")}">TST1002</a>'
    pages[_PORTAL_COURSES] = f"""
        <nav>{first}</nav>
        <section id="courses" aria-busy="true"><h3>My Courses</h3></section>
        <script>setTimeout(() => {{
            const list = document.querySelector('#courses');
            list.innerHTML = {json.dumps(first + second)};
            list.setAttribute('aria-busy', 'false');
        }}, 3200);</script>"""
    found = scraper.scrape_courses(page, "all", Console(quiet=True))
    assert [c.code for c in found] == ["TST1001", "TST1002"]


@pytest.mark.parametrize(
    "module",
    [
        '<section aria-busy="true"><h3>My Courses</h3></section>',
        '<section aria-busy="true" id="courses"></section>',
        '<section aria-busy="true" aria-label="我的课程"></section>',
    ],
)
def test_portal_busy_course_module_never_finishes(page: Page, pages: _Pages, module: str):
    pages[_PORTAL_COURSES] = f'<nav><a href="{_HOME}">TST1001</a></nav>{module}'
    with pytest.raises(TransientReadError, match="课程列表"):
        scraper.scrape_courses(page, "all", Console(quiet=True))


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("prior", [False, True], ids=["first", "new-course"])
def test_portal_nested_loading_keeps_new_course(
    cli: _Invoke,
    course_page: Page,
    pages: _Pages,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    prior: bool,
):
    """首扫和新增课程都没有旧范围兜底，不能只凭侧栏写出空清单。"""
    from bb_sync.core import due
    from conftest import sample_task

    path = tmp_path / "due.md"
    if prior:
        assert due.write_due_markdown(path, [Course("_1_1", "TST1001")], [])
    monkeypatch.setattr(scraper, "scrape_courses", scrape_courses)
    monkeypatch.setattr(
        scraper,
        "scrape_due_items",
        lambda p, c, console: [sample_task(c, "Homework 2")] if c.bb_id == "_2_1" else [],
    )
    first = f'<a href="{_HOME}">TST1001</a>'
    second = f'<a href="{_HOME.replace("_1_1", "_2_1")}">TST1002</a>'
    pages[_PORTAL_COURSES] = f"""
        <nav>{first}</nav>
        <section id="courses"><h3>My Courses</h3>
            <div><div id="loading" aria-busy="true">Loading…</div></div>
        </section>
        <script>setTimeout(() => {{
            const list = document.querySelector('#loading');
            list.innerHTML = {json.dumps(first + second)};
            list.setAttribute('aria-busy', 'false');
        }}, 3200);</script>"""
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert course_page.locator("#loading").get_attribute("aria-busy") == "false"
    assert data["courses"] == ["TST1001", "TST1002"]
    assert data["due_complete"] and data["due_file_status"] == "written"
    [item] = data["items" if command == "due" else "due_items"]
    assert (item["course_code"], item["title"]) == ("TST1002", "Homework 2")
    assert "Homework 2" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("heading", ["<h3>My Courses</h3>", '<span role="heading">我的課程</span>'])
def test_portal_nested_loading_never_finishes(page: Page, pages: _Pages, heading: str):
    pages[_PORTAL_COURSES] = f"""
        <nav><a href="{_HOME}">TST1001</a></nav>
        <section>{heading}<div aria-busy="true">Loading…</div></section>"""
    with pytest.raises(TransientReadError, match="课程列表"):
        scraper.scrape_courses(page, "all", Console(quiet=True))


@pytest.mark.parametrize("linked", [True, False])
def test_portal_busy_wrapper_without_box(page: Page, pages: _Pages, linked: bool):
    """display:contents 不生成自身布局框，子节点仍可见，不能误认成隐藏模板。"""
    second = _HOME.replace("_1_1", "_2_1")
    child = f'<a href="{second}">TST1002</a>' if linked else "<span>Loading…</span>"
    pages[_PORTAL_COURSES] = f"""
        <nav><a href="{_HOME}">TST1001</a></nav>
        <section id="courses"><div style="display:contents" aria-busy="true">
            {child}
        </div></section>"""
    with pytest.raises(TransientReadError, match="课程列表"):
        scraper.scrape_courses(page, "all", Console(quiet=True))


@pytest.mark.parametrize("hidden", ["hidden", 'aria-hidden="true"', 'style="display:none"'])
def test_portal_hidden_busy_link_does_not_block_visible_copy(
    page: Page, pages: _Pages, hidden: str
):
    """隐藏的加载模板不能覆盖有效标题或混入额外课程。已加载的折叠学期仍须读取。"""
    pages[_PORTAL_COURSES] = f"""
        <section {hidden}><div aria-busy="true" id="courses">
            <a href="{_HOME}">TST9999</a>
            <a href="{_HOME.replace("_1_1", "_3_1")}">TST1003</a>
        </div></section>
        <section aria-label="我的课程">
            <a href="{_HOME}">TST1001</a>
            <details><summary>上学期</summary>
                <a href="{_HOME.replace("_1_1", "_2_1")}">TST1002</a>
            </details>
            <aside><div aria-busy="true">Loading…</div></aside>
        </section>"""
    found = scraper.scrape_courses(page, "all", Console(quiet=True))
    assert [c.code for c in found] == ["TST1001", "TST1002"]


def test_portal_link_order_and_unrelated_sidebar(page: Page, pages: _Pages):
    pages[_PORTAL_COURSES] = f"""
        <a href="{_HOME}">打开课程</a><a href="{_HOME}">TST1001</a>
        <a href="/webapps/blackboard/execute/launcher?id=_2_1&amp;type=Course">TST1002</a>
        <section id="courseAnnouncements" aria-busy="true"><h3>Course Announcements</h3></section>
        <section id="courses" aria-busy="true" hidden><h3>My Courses</h3></section>
        <aside aria-busy="true">
            <a href="{_HOME.replace(BASE, "https://example.invalid")}">其他网站</a>
            <a href="{_HOME.replace("Course", "Organization")}">其他组织</a>
        </aside>"""
    found = scraper.scrape_courses(page, "all", Console(quiet=True))
    assert [(c.bb_id, c.code) for c in found] == [("_1_1", "TST1001"), ("_2_1", "TST1002")]


_LIST = f"{BASE}/webapps/blackboard/content/listContent.jsp?course_id=_1_1&content_id=_2_1"
_MENU = f'<nav id="courseMenu"><a href="{_LIST}">Content</a></nav>'


def _paper(number: int, body: str = "") -> str:
    return f"""<li id="contentListItem:_{number}_1">
        <img class="item_icon" alt="Veriguide Assignment">
        <h3><a href="/webapps/blackboard/content/contentWrapper.jsp">Paper {number}</a></h3>
        <div class="details">{body}</div>
    </li>"""


@pytest.mark.parametrize(
    "kept,lost",
    [
        ("Class on December 27, 2098.", "Quiz 1 on December 27, 2098."),
        ("Assignment 1 due December 27, 2098.", "Assignment 2 due December 27, 2098."),
    ],
)
def test_notice_loses_one_same_day_task(page: Page, pages: _Pages, kept: str, lost: str) -> None:
    """同日的另一项仍留在公告里，日期和提交动作都不足以证明正文完整。"""
    pages[scraper._ANNOUNCEMENT_URL] = f"""
        <ul id="announcementList"><li><h3>Schedule</h3>
        <div class="details"><p>December 10, 2098</p>
        <div class="vtbegenerated">{kept} <span id="brief">{lost}</span></div></div>
        <div class="announcementInfo"><p>Posted to: TST1001</p></div></li></ul>
        <script>setTimeout(() => document.querySelector('#brief').remove(), 1450)</script>"""
    with pytest.raises(TransientReadError, match="消失"):
        scraper.scrape_announcement_entries(page)
    assert page.locator(".vtbegenerated").inner_text().strip() == kept


@pytest.mark.parametrize("source", ["announcement", "content"])
@pytest.mark.parametrize("state", ["ready", "empty", "hidden", "template", "batch", "unrelated"])
def test_empty_hint(
    page: Page, pages: _Pages, source: str, state: str, record_property: Callable
) -> None:
    """隐藏的空提示是模板，只有可见且确属该列表的提示才能代表真正的空页。"""
    if source == "content":
        name = "content_listContainer"
        row = _paper(3)
    else:
        name = "announcementList"
        row = """<li><h3>Paper 3</h3>
        <div class="details"><div class="vtbegenerated">Submit the report.</div></div>
        <div class="announcementInfo"><p>Posted to: TST1001</p></div></li>"""
    second = _paper(4) if source == "content" else row.replace("Paper 3", "Paper 4")
    contents = {
        "template": '<li class="noItems" style="display:none">No items</li>' + row,
        "unrelated": row.replace("</li>", '<aside class="noItems">No attachments</aside></li>'),
        "batch": row,
        "ready": row,
        "empty": '<li class="noItems">No items</li>',
        "hidden": '<li class="noItems" hidden>No items</li>',
    }
    html = f'<main id="contentPanel"><ul id="{name}">{contents[state]}</ul></main>'
    if state in {"hidden", "batch"}:
        html += _insert_later("#" + name, row if state == "hidden" else row + second)
    started = monotonic()
    if source == "content":
        pages.update({_HOME: _MENU, _LIST: html})
        result = scan_content_tree(
            page, Course("_1_1", "TST1001"), max_depth=2, keywords={}, collect_files=False
        )
        assert not result.errors, result.errors
        titles = [e.title for e in result.entries]
    else:
        pages[scraper._ANNOUNCEMENT_URL] = html
        titles = [entry["title"] for entry in scraper.scrape_announcement_entries(page)]
    elapsed = monotonic() - started
    if state != "empty":
        page.locator("h3").first.wait_for(timeout=5000)
    if state == "batch":
        page.get_by_text("Paper 4", exact=True).wait_for(timeout=5000)
    final = page.locator("h3").all_text_contents()
    expected = [] if state == "empty" else ["Paper 3"]
    if state == "batch":
        expected.append("Paper 4")
    assert final == expected
    record_property(
        "observation",
        json.dumps(
            dict(case=f"{source}-{state}", titles=titles, final=final, seconds=round(elapsed, 2))
        ),
    )
    assert titles == final


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("case", ["placeholder", "redirect"])
def test_content_with_attachment(
    case: str,
    command: str,
    cli: _Invoke,
    course_page: Page,
    pages: _Pages,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空提示被替换或课程首页直达目录时，正文和附件仍应一起读到。"""
    monkeypatch.setattr(service.content, "scan_content_tree", scan_content_tree)
    monkeypatch.setattr(scraper, "scrape_due_items", scrape_due_items)
    attachments = []

    def download(self, item, *args):
        attachments.append(item.url)
        return "exists", item.name

    monkeypatch.setattr(service.downloader.DownloadSession, "download_item", download)
    file_url = f"{BASE}/bbcswebdav/brief.pdf"
    row = _paper(3, f'请于2098年12月26日17:00前提交论文。<a href="{file_url}">Brief.pdf</a>')
    if case == "placeholder":
        pages[_HOME] = _HTML.replace("__CASE__", "empty") + _MENU
        pages[_LIST] = (
            '<ul id="content_listContainer"><li class="noItems">No items</li></ul>'
            + _insert_later("#content_listContainer", row, delay=2850)
        )
    else:
        pages[_HOME] = f'<script>history.replaceState(null, "", "{_LIST}")</script>' + _MENU
        pages[_LIST] = _MENU + f'<ul id="content_listContainer">{row}</ul>'
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [coverage] = data["due_coverage"]
    assert coverage["content_ok"] and not coverage["content_retries"]
    assert course_page.locator("h3").all_text_contents() == ["Paper 3"]
    assert [t["title"] for t in data["items" if command == "due" else "due_items"]] == ["Paper 3"]
    assert attachments == ([file_url] if command == "run" else [])
    path = tmp_path / "due.md"
    if case == "placeholder":
        assert coverage["todo_ok"] and data["due_complete"]
        assert "Paper 3" in path.read_text(encoding="utf-8")
    else:
        assert not coverage["todo_ok"] and not data["due_complete"]
        assert data["due_file_status"] == "skipped_incomplete" and not path.exists()


@pytest.mark.parametrize("keep_body", [True, False], ids=["intact", "lost"])
def test_content_recheck(
    keep_body: bool,
    record_property: Callable,
    cli: _Invoke,
    course_page: Page,
    pages: _Pages,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次清单只有旧论文，次日先见新论文，复查找回旧论文但新论文只剩入口。"""
    monkeypatch.setattr(service.content, "scan_content_tree", scan_content_tree)
    pages[_HOME] = _MENU
    old = _paper(3)
    body = "纸质版提交时间为2098年4月15-16日课堂上。请在提交纸质版前上传电子版。字数不低于1500字。"
    new = _paper(4, body)
    snapshots = [old, new, old + (new if keep_body else _paper(4))]
    visits: list[str] = []

    def folder() -> str:
        rows = snapshots[min(len(visits), 2)]
        visits.append(rows)
        return f'<ul id="content_listContainer">{rows}</ul>'

    pages[_LIST] = folder
    command = ["--json", "due", "--root", str(tmp_path)]
    first = cli(command)
    assert first.exit_code == 0, first.stderr
    assert first.json()["due_complete"] and len(first.json()["items"]) == 1
    path = tmp_path / "due.md"
    before = file_snapshot(path)
    started = monotonic()
    second = cli(command)
    elapsed = monotonic() - started
    assert second.exit_code == 0, second.stderr
    result = second.json()
    assert len(visits) == 3 and result["due_coverage"][0]["content_rechecks"] == 1
    assert course_page.locator("h3").all_text_contents() == ["Paper 3", "Paper 4"]
    observed = dict(
        case="recheck-" + ("intact" if keep_body else "lost"),
        titles=[item["title"] for item in result["items"]],
        status=result["due_file_status"],
        complete=result["due_complete"],
        preserved=file_snapshot(path) == before,
        seconds=round(elapsed, 2),
        details=[
            (item["content_id"], item["due_window"], item["deliverables"], item["requirements"])
            for item in result["items"]
        ],
        has_requirement="1500字" in path.read_text(encoding="utf-8"),
    )
    record_property("observation", json.dumps(observed, ensure_ascii=False))
    if keep_body:
        assert result["due_complete"] and len(result["items"]) == 2
        paper = next(item for item in result["items"] if item["content_id"] == "_4_1")
        assert paper["due_window"] and len(paper["deliverables"]) == 2 and paper["requirements"]
        assert "1500字" in path.read_text(encoding="utf-8")
    else:
        assert result["due_file_status"] == "skipped_incomplete" and not result["due_complete"], (
            observed
        )
        assert file_snapshot(path) == before


@pytest.mark.parametrize(
    "change",
    [
        "button.type = 'submit'",
        "button.setAttribute('aria-label', 'Mark all as read')",
        "button.setAttribute('aria-labelledby', 'action')",
        "button.title = 'Submit assignment'",
        "button.querySelector('.newItemCount').setAttribute('aria-label', 'Delete')",
        "button.dataset.action = 'mark-all-read'",
        "button.firstChild.textContent = 'Mark all as read '",
        "button.setAttribute('onclick', 'document.body.dataset.clicks++')",
        "button.setAttribute('aria-controls', 'week')",
        "button.setAttribute('aria-expanded', 'true')",
        "button.setAttribute('aria-disabled', 'true')",
        "button.setAttribute('formaction', '/submit')",
        "button.parentNode.append(button.cloneNode(true))",
        "list.after(list.cloneNode(true))",
        "list.hidden = false",
        "list.innerHTML = '<li>加载中</li>'",
        "button.querySelector('.newItemCount').textContent = '(0)'",
        "list.parentNode.setAttribute('aria-busy', 'true')",
    ],
)
def test_ambiguous_expansion_is_skipped(page: Page, pages: _Pages, change: str) -> None:
    """只改变按需加载页上的一个条件，直接核对保护条件，不等待完整轮询超时。"""
    pages[_HOME] = _HTML.replace("__CASE__", "lazy")
    page.goto(_HOME)
    page.evaluate(
        """() => {
            const button = document.querySelector('button[aria-controls=future]');
            const list = document.querySelector('#future');
            document.addEventListener('click', () => document.body.dataset.clicked = 'yes', true);
            """
        + change
        + "}"
    )
    attempted: set[str] = set()
    scraper._expand_due_group(page, Course("_1_1", "TST1001"), "dueView", attempted)
    assert not attempted
    assert page.locator("body").get_attribute("data-clicked") is None
    assert page.url == _HOME


@pytest.mark.parametrize(
    "change",
    [
        "button.firstChild.textContent = 'Today '",
        "setTimeout(() => button.setAttribute('aria-label', 'Other action'), 0)",
        "button.replaceWith(button.cloneNode(true))",
        "list.replaceWith(list.cloneNode(true))",
        "button.onclick = () => {}",
        "button.style.opacity = '0'",
        "setTimeout(() => button.title = 'Other action', 50)",
        "setTimeout(() => button.onclick = () => {}, 50)",
        "setTimeout(() => document.body.insertAdjacentHTML('beforeend', "
        "'<div style=position:fixed;inset:0;z-index:9></div>'), 50)",
        "document.querySelector('dialog').showModal()",
        "list.id = 'new'; button.setAttribute('aria-controls', 'new')",
    ],
)
def test_group_changed_during_hover(page: Page, pages: _Pages, change: str):
    pages[_HOME] = _HTML.replace("__CASE__", "lazy")
    page.goto(_HOME)
    page.evaluate(
        """() => {
            const button = document.querySelector('[aria-controls=future]');
            const list = document.querySelector('#future');
            button.addEventListener('mouseenter', () => {"""
        + change
        + "});}"
    )
    attempted: set[str] = set()
    scraper._expand_due_group(page, Course("_1_1", "TST1001"), "dueView", attempted)
    assert "future" in attempted
    scraper._expand_due_group(page, Course("_1_1", "TST1001"), "dueView", attempted)
    assert page.locator("body").get_attribute("data-clicks") == "0"


@pytest.mark.parametrize("source", ["todo", "announcement", "content"])
def test_invisible_hint_alone_never_confirms_empty(page: Page, pages: _Pages, source: str):
    hint = '<li class="noItems" aria-hidden="true">No items</li>'
    if source == "todo":
        pages[_HOME] = _HTML.replace("__CASE__", "empty").replace(
            '<li class="noItems">No upcoming items</li>', hint
        )
        with pytest.raises(scraper.IncompleteDueError, match="明确的空列表提示"):
            scrape_due_items(page, Course("_1_1", "TST1001"), Console(quiet=True))
    elif source == "announcement":
        pages[scraper._ANNOUNCEMENT_URL] = f'<ul id="announcementList">{hint}</ul>'
        with pytest.raises(TransientReadError, match="公告"):
            scraper.scrape_announcement_entries(page)
    else:
        pages[_HOME] = _MENU
        pages[_LIST] = (
            '<main id="contentPanel"><aside class="noItems">Other panel</aside>'
            f'<ul id="content_listContainer">{hint}</ul></main>'
        )
        result = scan_content_tree(
            page, Course("_1_1", "TST1001"), max_depth=2, keywords={}, collect_files=False
        )
        assert result.errors and not result.entries and result.retries == 1


def test_second_menu_folder_after_network_idle(page: Page, pages: _Pages):
    later = _LIST.replace("content_id=_2_1", "content_id=_5_1")
    pages[_HOME] = _MENU + _insert_later(
        "#courseMenu", f'<a href="{_LIST}">Content</a><a href="{later}">Assignments</a>'
    )
    for url, number in [(_LIST, 3), (later, 4)]:
        pages[url] = f'<ul id="content_listContainer">{_paper(number)}</ul>'
    scan = scan_content_tree(
        page, Course("_1_1", "TST1001"), max_depth=2, keywords={}, collect_files=False
    )
    assert not scan.errors and scan.pages == 2 and not scan.retries
    assert {e.title for e in scan.entries} == {"Paper 3", "Paper 4"}


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize(
    "case",
    ["visible", "late-group", "lazy", "empty-then-rows", "lost-menu", "lost-todo", "recover-menu"],
)
def test_shared_home_keeps_independent_coverage(
    command: str,
    case: str,
    cli: _Invoke,
    course_page: Page,
    pages: _Pages,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """菜单和 To Do 共用同一主页，任一方首帧消失的条目仍需独立复查。"""
    monkeypatch.setattr(service.content, "scan_content_tree", scan_content_tree)
    monkeypatch.setattr(scraper, "scrape_due_items", scrape_due_items)
    visits = []
    menu = _MENU
    script = ""
    scenario = case
    if case == "empty-then-rows":
        scenario = "first-empty"
    elif case == "lost-menu":
        scenario = "visible"
        second = _LIST.replace("content_id=_2_1", "content_id=_7_1")
        menu = menu.replace("</nav>", f'<a href="{second}" id="brief">Other</a></nav>')
        script = "setTimeout(() => document.querySelector('#brief')?.remove(), 280)"
    elif case == "lost-todo":
        scenario = "visible"
        script = "setTimeout(() => document.querySelector('#future').parentNode.remove(), 280)"

    def home():
        visits.append(_HOME)
        if case == "recover-menu":
            if len(visits) == 1:
                return _HTML.replace("__CASE__", "missing")
            return _HTML.replace("__CASE__", "visible") + menu
        html = _HTML.replace("__CASE__", scenario)
        if case == "empty-then-rows":
            html = html.replace("}, 1900);", "}, 3000);")
        return html + menu + f"<script>{script}</script>"

    pages[_HOME] = home
    pages[_LIST] = '<ul id="content_listContainer"><li class="noItems">No items</li></ul>'
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [coverage] = data["due_coverage"]
    assert coverage["todo_ok"] is (case != "lost-todo")
    assert coverage["content_ok"] is (case != "lost-menu")
    if case.startswith("lost-"):
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert not (tmp_path / "due.md").exists()
        assert coverage["page_retries"] == int(case == "lost-todo")
        assert coverage["content_retries"] == int(case == "lost-menu")
        return
    assert visits == [_HOME] * (2 if case == "recover-menu" else 1)
    assert data["due_complete"] and coverage["page_retries"] == 0
    assert coverage["content_retries"] == int(case == "recover-menu")
    assert sorted(t["title"] for t in data["items" if command == "due" else "due_items"]) == _TITLES


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize(
    "case", ["added", "clock", "revised", "lost", "blocked", "lazy", "unchanged"]
)
def test_shared_home_delayed_menu(
    command: str,
    case: str,
    cli: _Invoke,
    course_page: Page,
    pages: _Pages,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """菜单延迟就绪时，同一页上晚到的行和时刻也必须参与最后核对。"""
    monkeypatch.setattr(service.content, "scan_content_tree", scan_content_tree)
    monkeypatch.setattr(scraper, "scrape_due_items", scrape_due_items)
    visits = 0
    menu = _MENU.replace("<nav ", '<nav aria-busy="true" ')
    initial = "visible" if case == "lost" else "missing"
    change = {
        "added": "second()",
        "lazy": "group('future', 'Future', 1, '', true)",
        "clock": "stamp.textContent = 'Due 04/15/2098 17:00'",
        "revised": "stamp.textContent = 'Due 04/15/2098 18:00'",
        "lost": "document.querySelector('#future').parentNode.remove()",
        "blocked": """group('future', 'Future', 1, '', true);
                      document.querySelector('dialog').showModal()""",
        "unchanged": "",
    }[case]

    def home() -> str:
        nonlocal visits
        visits += 1
        # 首次先让 To Do 达到稳定状态，再改变任务。重访时直接给出变化后的状态。
        return (
            _HTML.replace("__CASE__", initial)
            + menu
            + f"""<script>
            const stamp = document.querySelector('#week .due');
            if ({json.dumps(case)} === 'revised') stamp.textContent += ' 17:00';
            setTimeout(() => {{ {change} }}, {3200 if visits == 1 else 0});
            setTimeout(() => {{
                const rows = [...document.querySelectorAll('#dueView .due')].map(n => n.textContent);
                sessionStorage.setItem('firstRows', sessionStorage.getItem('firstRows') || JSON.stringify(rows));
                document.getElementById('courseMenu').removeAttribute('aria-busy');
            }}, {4100 if visits == 1 else 0});
        </script>"""
        )

    pages[_HOME] = home
    pages[_LIST] = f'<ul id="content_listContainer">{_paper(3)}</ul>'
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [coverage] = data["due_coverage"]
    expected = {"Homework 1": {"clock": "17:00", "revised": "18:00"}.get(case)}
    if case in {"added", "lazy"}:
        expected["Homework 2"] = None
    # 离开主页后仍可核对菜单就绪时的实际 DOM 和跨导航点击数。
    rows = course_page.evaluate("JSON.parse(sessionStorage.getItem('firstRows'))")
    clicks = course_page.evaluate("sessionStorage.getItem('clicks')")
    if case == "lazy":
        # 分组可能在菜单就绪前或后完成按需加载，但只能展开一次。
        assert clicks == "1"
        assert rows in (["Due 04/15/2098"], ["Due 04/15/2098"] * 2)
    else:
        assert not clicks
        assert rows == [f"Due 04/15/2098 {clock or ''}".strip() for clock in expected.values()]
    assert coverage["content_ok"] and not coverage["content_retries"]
    items = data["items" if command == "due" else "due_items"]
    assert any(item["title"] == "Paper 3" for item in items)
    path = tmp_path / "due.md"
    if case in {"lost", "blocked"}:
        assert not coverage["todo_ok"] and not data["due_complete"]
        assert data["due_file_status"] == "skipped_incomplete" and not path.exists()
        return
    assert visits == 1 and coverage["page_retries"] == 0
    assert data["due_complete"] and data["due_file_status"] == "written"
    assert {t["title"]: t["due_time"] for t in items if "todo" in t["sources"]} == expected
    text = path.read_text(encoding="utf-8")
    assert all(title in text and (not clock or clock in text) for title, clock in expected.items())


_GRADES = f"{BASE}{GRADEBOOK_PATH}?course_id=_1_1"


def _grade_table(rows: str, *, busy: bool = False) -> str:
    flag = 'aria-busy="true"' if busy else ""
    return f'<div id="contentPanel"><div class="gradeTableNew" {flag}>{rows}</div></div>'


def _grade_row(number: int, due: str = "", *, item_name: bool = False) -> str:
    attr = 'class="itemName"' if item_name else f'id="_{number}_1"'
    return f"""<div class="sortable_item_row">
        <div class="cell gradable"><span {attr}>Homework {number}</span>{due}</div>
        <div class="cell activity"><span class="activityType">Graded</span>
            <span class="lastActivityDate">12/31/30</span></div>
        <div class="cell grade"><span class="grade">89</span>
            <span class="pointsPossible">100</span></div></div>"""


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("case", ["label", "item-name", "second", "existing", "last-activity"])
def test_my_grades_deadline_fields(
    command: str,
    case: str,
    cli: _Invoke,
    course_page: Page,
    pages: _Pages,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """其他来源均为空，显式截止栏不能漏读，也不能采用相邻的最后活动日期。"""
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", read_grade_deadlines)
    path = tmp_path / "due.md"
    args = ["--json", command, "--root", str(tmp_path)]
    original = _grade_row(1, '<span class="activityType">Due: 12/20/30</span>')
    if case in {"second", "existing"}:
        pages[_GRADES] = _grade_table(original)
        seed = cli(args)
        assert seed.exit_code == 0 and seed.json()["due_file_status"] == "written"
        assert "Homework 1" in path.read_text(encoding="utf-8")
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n{_NOTE}\n")

    expected = {"Homework 1": "2030-12-20"}
    if case == "second":
        rows = original + _grade_row(2, '<span class="dueDate">12/21/30</span>')
        expected["Homework 2"] = "2030-12-21"
    elif case == "last-activity":
        rows = _grade_row(1)
        expected = {}
    else:
        date = "12/20/30" if case == "item-name" else "Due: 12/20/30"
        rows = _grade_row(1, f'<span class="dueDate">{date}</span>', item_name=case == "item-name")
    pages[_GRADES] = _grade_table(rows)
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [coverage] = data["due_coverage"]
    assert data["due_complete"] and coverage["grades_ok"]
    assert coverage["grade_dates"] == len(expected)
    items = data["items" if command == "due" else "due_items"]
    assert {item["title"]: item["due_date"] for item in items} == expected
    assert all(item["sources"] == ["grades"] for item in items)
    if case in {"second", "existing"}:
        text = path.read_text(encoding="utf-8")
        assert _NOTE in text and all(title in text for title in expected)


@pytest.mark.parametrize(
    ("case", "count"),
    [
        ("sidebar-loading", None),
        ("empty-loading", None),
        ("partial", None),
        ("empty", 0),
        ("full-sidebar", 2),
    ],
)
def test_my_grades_table_readiness(
    case: str,
    count: int | None,
    cli: _Invoke,
    course_page: Page,
    pages: _Pages,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一份成绩表同时验证成绩写入和待办来源，旁栏不参与空表判定。"""
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", read_grade_deadlines)
    # 这里都是静态页面，保留每次 DOM 采样和重试，只省去轮询间的等待。
    monkeypatch.setattr(course_page, "wait_for_timeout", lambda ms: None)
    row = _grade_row(1, '<span class="dueDate">12/20/30</span>')
    rows = row + _grade_row(2, '<span class="dueDate">12/21/30</span>')
    pages[_GRADES] = _grade_table(rows)
    args = ["--json", "grades", "--write"]
    seed = cli(args)
    assert seed.exit_code == 0, seed.stderr
    [prior] = seed.json()["courses"]
    path = Path(prior["path"])
    before = file_snapshot(path)
    assert [item["title"] for item in prior["items"]] == _TITLES

    empty = '<p class="noItems">No items</p>'
    loading = "<p>Loading...</p>"
    table = {
        "sidebar-loading": loading,
        "empty-loading": empty + loading,
        "partial": row + "<p>Loading more...</p>",
        "empty": empty,
        "full-sidebar": rows,
    }[case]
    html = _grade_table(table)
    if "sidebar" in case:
        aside = '<aside class="noItems">No attachments</aside>'
        html = html.replace('<div id="contentPanel">', '<div id="contentPanel">' + aside)
    pages[_GRADES] = html
    result = cli(args)
    due = cli(["--json", "due", "--root", str(tmp_path)])
    assert due.exit_code == 0, due.stderr
    data = due.json()
    [coverage] = data["due_coverage"]
    if count is None:
        assert file_snapshot(path) == before
        assert result.exit_code == 5 and "读取成绩失败" in result.stderr
        assert not coverage["grades_ok"] and data["grades_failed"] == 1
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert not (tmp_path / "due.md").exists()
    else:
        assert result.exit_code == 0, result.stderr
        [saved] = result.json()["courses"]
        assert [item["title"] for item in saved["items"]] == _TITLES[:count]
        assert Path(saved["path"]) == path and (b"Homework 2" in path.read_bytes()) == (count == 2)
        assert coverage["grades_ok"] and coverage["grade_dates"] == count
        assert data["due_complete"] and data["due_file_status"] == "written"


@pytest.mark.parametrize("case", ["busy", "loading", "wrong-course", "empty"])
def test_my_grades_write_isolated(
    case: str,
    cli: _Invoke,
    course_page: Page,
    pages: _Pages,
    courses: list[Course],
) -> None:
    """首课异常不能损坏已有成绩，也不能阻止下一门课写入。明确空态仍可正常读取。"""
    args = ["--json", "grades", "--write"]
    rows = _grade_row(1, '<span class="dueDate">Due: 12/20/30</span>') + _grade_row(2)
    pages[_GRADES] = _grade_table(rows) + '<div id="finalGrade"><span class="grade">91</span></div>'
    first = cli(args)
    assert first.exit_code == 0, first.stderr
    [prior] = first.json()["courses"]
    assert prior["total"]["grade"] == "91"
    assert [item["title"] for item in prior["items"]] == _TITLES
    assert prior["items"][0]["due_text"] == "12/20/30"
    path = Path(prior["path"])
    before = file_snapshot(path)
    assert b"Homework 2" in before[0]

    pages[_GRADES] = {
        "busy": _grade_table(_grade_row(1), busy=True),
        "loading": _grade_table("<p>Loading...</p>", busy=True),
        "wrong-course": _grade_table(_grade_row(3))
        + """<script>setTimeout(() => history.replaceState(null, '', '?course_id=_2_1'), 150)</script>""",
        "empty": _grade_table('<p class="noItems">No items</p>'),
    }[case]
    courses.append(Course("_2_1", "TST1002"))
    pages[f"{BASE}{GRADEBOOK_PATH}?course_id=_2_1"] = _grade_table(_grade_row(4))
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    saved = {c["course_id"]: c for c in data["courses"]}
    assert b"Homework 4" in Path(saved["_2_1"]["path"]).read_bytes()
    if case == "empty":
        assert data["failed"] == 0 and saved["_1_1"]["items"] == []
    else:
        assert data["failed"] == 1 and "_1_1" not in saved
        assert file_snapshot(path) == before


@pytest.mark.parametrize(
    "case", ["empty-due", "ambiguous", "unlabeled", "filtered", "short", "empty-loading"]
)
def test_gradebook_rejects_uncertain_views(page: Page, case: str) -> None:
    """页内两个读取器应同时拒绝无法确认的字段、分组和加载状态。"""
    row = _grade_row(1, '<span class="dueDate">12/20/30</span>')
    html = {
        "empty-due": _grade_row(1, '<span class="dueDate"></span>'),
        "ambiguous": _grade_row(
            1,
            '<span class="dueDate">12/20/30</span><span class="activityType">Due: 12/21/30</span>',
        ),
        "unlabeled": _grade_row(1, '<span class="activityType">12/20/30</span>'),
        "filtered": row + """<a class="selected" onclick="mygrades.filter('G', true)">Graded</a>""",
        "short": row.replace(
            'class="sortable_item_row"', 'class="sortable_item_row" aria-setsize="2"'
        ),
        "empty-loading": '<p class="noItems">Loading...</p>',
    }[case]
    page.set_content(_grade_table(html))
    due_view = page.evaluate(gradebook.deadline_script(check_term=False))
    grades_view = page.evaluate(gradebook.GRADES_VIEW)
    assert due_view is None or isinstance(due_view, dict) and "partial" in due_view
    assert grades_view is None or grades_view["partial"]


def test_my_grades_stale_and_score_privacy(page: Page, pages: _Pages) -> None:
    """用同一份页面检验过期筛选、0 分、未公布、独立截止栏及待办数据边界。"""
    course = Course("_1_1", "2026-27 Term 1 TST1001")
    row = (
        _grade_row(1)
        .replace("Graded", "Upcoming")
        .replace("89", "-")
        .replace('class="sortable_item_row"', 'class="sortable_item_row" data-published="false"')
    )
    row = row.replace(
        '<div class="cell activity">',
        '<div class="dueDate">03/01/26</div><div class="cell activity">',
    )
    zero = row.replace("Homework 1", "Zero").replace('class="grade">-', 'class="grade">0')
    scored = row.replace("Homework 1", "Scored").replace('class="grade">-', 'class="grade">84.37')
    scored = scored.replace(
        'class="cell grade">', 'class="cell grade"><span class="feedback">Private note</span>'
    )
    pages[_GRADES] = _grade_table(row + zero + scored)
    dates = read_grade_deadlines(page, course)
    assert [title for title, _ in dates] == ["Zero", "Scored"]
    assert all(ev.day and ev.day.isoformat() == "2026-03-01" for _, ev in dates)
    snapshot = page.evaluate(gradebook.deadline_script(check_term=True))
    assert [meta["has_grade"] for _, _, meta in snapshot] == [False, True, True]
    assert all(value not in json.dumps(snapshot) for value in ("84.37", "Private note", "12/31/30"))
    parsed = service.grades_scraper.scrape_course_grades(page, course, Console(quiet=True))
    assert parsed.hidden_stale == 1 and [item.title for item in parsed.items] == ["Zero", "Scored"]
    assert [item.grade for item in parsed.items] == ["0", "84.37"]
    assert parsed.items[1].feedback == "Private note"


def test_my_grades_alternate_title_and_separate_label(page: Page) -> None:
    html = _grade_row(
        1, '<div class="activityType">Due Date:</div><div class="dueDate">12/21/30</div>'
    )
    html = html.replace("cell gradable", "cell item").replace(
        '<span id="_1_1">Homework 1</span>', "<a>Homework 1</a>"
    )
    page.set_content(_grade_table(html))
    [row] = page.evaluate(gradebook.deadline_script(check_term=False))
    assert row[:2] == ["Homework 1", "12/21/30"] and row[2]["explicit"]
    result = page.evaluate(gradebook.GRADES_VIEW)
    assert not result["partial"] and result["rows"][0]["due_text"] == row[1]


def test_gradebook_separate_due_next_to_last_activity(page: Page) -> None:
    """独立的截止栏目可与最后活动同格，只接收前者。"""
    row = _grade_row(1).replace(
        '<span class="lastActivityDate">',
        '<span class="dueDate">Due: 12/20/30</span><span class="lastActivityDate dueDate">',
    )
    page.set_content(_grade_table(row))
    [entry] = page.evaluate(gradebook.deadline_script(check_term=False))
    assert entry[1] == "Due: 12/20/30"
    frame = page.evaluate(gradebook.GRADES_VIEW)
    assert not frame["partial"]
    [grade] = frame["rows"]
    assert grade["due_text"] == entry[1] and grade["last_activity"] == "12/31/30"


def test_gradebook_nested_date_keeps_parent_clock(page: Page) -> None:
    """同一个截止字段拆成日期和时间展示时，应保留整个父标签。"""
    row = _grade_row(
        1, '<span class="activityType">Due: <span class="dueDate">12/20/30</span> 11:59 PM</span>'
    )
    page.set_content(_grade_table(row))
    [entry] = page.evaluate(gradebook.deadline_script(check_term=False))
    assert entry[1] == "Due: 12/20/30 11:59 PM"
    frame = page.evaluate(gradebook.GRADES_VIEW)
    assert not frame["partial"] and frame["rows"][0]["due_text"] == entry[1]


@pytest.mark.parametrize("field", ["activityType", "dueDate"])
def test_gradebook_css_cannot_change_saved_deadline_text(page: Page, field: str) -> None:
    """站点用 CSS 大写显示日期，不能因此改写待办证据和勾选清单。"""
    stamp = "Due: Dec 20, 2030"
    row = _grade_row(1, f'<span class="{field}">{stamp}</span>')
    page.set_content("<style>.gradable { text-transform: uppercase }</style>" + _grade_table(row))
    assert page.locator(f".gradable .{field}").inner_text() == stamp.upper()
    for check_term in (True, False):
        [entry] = page.evaluate(gradebook.deadline_script(check_term=check_term))
        assert entry[:2] == ["Homework 1", stamp]
    [grade] = page.evaluate(gradebook.GRADES_VIEW)["rows"]
    assert grade["due_text"] == stamp
