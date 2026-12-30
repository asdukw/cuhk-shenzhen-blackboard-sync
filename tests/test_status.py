"""``bb-sync status`` 的离线测试：状态解析、文件名提取与 CLI 输出契约。"""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as PWError

from bb_sync.blackboard.models import AssignmentLink, Course, StatusStats, SubmissionItem
from bb_sync.core import status as status_core
from bb_sync.core.errors import AuthError, NetworkError


def _course() -> Course:
    return Course(bb_id="_18482_1", title="CSC5010 Artificial Intelligence")


def test_normalize_status_prefers_grading_icon() -> None:
    assert (
        status_core.normalize_status(
            "Upcoming",
            "In Progress",
            "sortable_item_row upcoming_item_row row expanded",
        )
        == "grading"
    )


def test_normalize_status_reads_row_class() -> None:
    assert status_core.normalize_status("", "", "submitted_item_row") == "submitted"
    assert status_core.normalize_status("", "", "graded_item_row") == "graded"


def test_parse_grade_rows_keeps_due_activity_and_grade() -> None:
    rows = [
        {
            "title": "Project 1 or 2",
            "due_text": "Due: Dec 26, 2026",
            "last_activity": "Dec 6, 2026 8:34 PM",
            "status_text": "Submitted",
            "status_alt": "",
            "grade": "-",
            "points_possible": "/100",
            "row_class": "sortable_item_row submitted_item_row row expanded",
        }
    ]
    items = status_core.parse_grade_rows(rows, _course())

    assert len(items) == 1
    item = items[0]
    assert item.course_code == "CSC5010"
    assert item.title == "Project 1 or 2"
    assert item.due_text == "Dec 26, 2026"
    assert item.last_activity == "Dec 6, 2026 8:34 PM"
    assert item.status == "submitted"
    assert item.points_possible == "/100"


def test_parse_grade_rows_skips_empty_title() -> None:
    assert status_core.parse_grade_rows([{"title": "  "}], _course()) == []


def test_parse_grade_rows_skips_total_rows() -> None:
    rows = [{"title": "Weighted Total"}, {"title": "Total"}]
    assert status_core.parse_grade_rows(rows, _course()) == []


def test_parse_submission_files_uses_download_file_name() -> None:
    anchors = [
        {
            "href": (
                "https://bb.cuhk.edu.cn/webapps/assignment/download?"
                "course_id=_18482_1&attempt_id=_4582572_1&file_id=_3189836_1"
                "&fileName=csc5010_project2_submission_226040383.zip"
            ),
            "text": "Download",
            "cls": "download button-1",
        },
        {
            "href": "https://bb.cuhk.edu.cn/bbcswebdav/pid-691164-dt-content-rid-1/xid-1",
            "text": "Word2vec-Ding-2026.pdf",
            "cls": "",
        },
        {
            "href": "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?mode=view",
            "text": "csc5010_project2_submission_226040383.zip",
            "cls": "attachment genericFile selected",
        },
    ]
    assert status_core.parse_submission_files(anchors) == (
        "csc5010_project2_submission_226040383.zip",
    )


def test_parse_submission_files_ignores_instruction_attachments() -> None:
    anchors = [
        {
            "href": "https://bb.cuhk.edu.cn/bbcswebdav/pid-691164-dt-content-rid-1/xid-1",
            "text": "Word2vec-Ding-2026.pdf",
            "cls": "",
        }
    ]
    assert status_core.parse_submission_files(anchors) == ()


def test_match_assignment_link_tolerates_spacing_and_case() -> None:
    link = AssignmentLink(
        title="Project 1 or 2",
        url="https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_691164_1",
        content_id="_691164_1",
    )
    assert status_core.match_assignment_link("project 1or2", [link]) == link


def test_match_assignment_link_does_not_match_old_prefixed_items() -> None:
    project_3 = AssignmentLink(
        title="Project 3",
        url="https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_691165_1",
        content_id="_691165_1",
    )
    homework_1 = AssignmentLink(
        title="Homework 1",
        url="https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_667756_1",
        content_id="_667756_1",
    )
    assert status_core.match_assignment_link("NLP Project 3", [project_3]) is None
    assert (
        status_core.match_assignment_link("Computer homework 1 (search algorithm)", [homework_1])
        is None
    )


def test_match_assignment_link_allows_title_prefix() -> None:
    homework = AssignmentLink(
        title="Homework 6 Probabilistic Reasoning",
        url="https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_682066_1",
        content_id="_682066_1",
    )
    assert status_core.match_assignment_link("Homework 6", [homework]) == homework


def test_status_json_contract(cli, monkeypatch) -> None:
    from bb_sync.core import service

    stats = StatusStats(
        courses=["CSC5010"],
        items=[
            SubmissionItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Project 4",
                status="grading",
                due_text="Dec 26, 2026",
                last_activity="Dec 6, 2026 9:10 PM",
                content_id="_691169_1",
                submitted_at="12/6/26 9:10 PM",
                files=("csc5010_project4_submission_226040383.zip",),
            )
        ],
    )
    monkeypatch.setattr(service, "collect_status", lambda _options: stats)

    result = cli(["--json", "status", "--course", "CSC5010"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["total"] == 1
    assert payload["items"][0]["status"] == "grading"
    assert payload["items"][0]["submitted_at"] == "12/6/26 9:10 PM"
    assert payload["items"][0]["files"] == ["csc5010_project4_submission_226040383.zip"]


def test_status_human_table_uses_chinese_status(cli, monkeypatch) -> None:
    from bb_sync.core import service

    stats = StatusStats(
        courses=["CSC5010"],
        items=[
            SubmissionItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Project 3",
                status="submitted",
                submitted_at="12/6/26 8:36 PM",
                files=("csc5010_project3_submission_226040383.zip",),
            )
        ],
    )
    monkeypatch.setattr(service, "collect_status", lambda _options: stats)

    result = cli(["status", "--course", "CSC5010"])

    assert result.exit_code == 0
    assert "已提交" in result.stdout
    assert "csc5010_project3_submission_226040383.zip" in result.stdout


def test_status_human_hides_duplicate_last_activity(cli, monkeypatch) -> None:
    from bb_sync.core import service

    stats = StatusStats(
        courses=["CSC5010"],
        items=[
            SubmissionItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Project 3",
                status="submitted",
                submitted_at="12/6/26 8:36 PM",
                last_activity="Dec 6, 2026 8:36 PM",
            )
        ],
    )
    monkeypatch.setattr(service, "collect_status", lambda _options: stats)

    result = cli(["status", "--course", "CSC5010"])

    assert result.exit_code == 0
    assert "回执: 12/6/26 8:36 PM" in result.stdout
    assert "最后活动:" not in result.stdout


def test_status_defaults_to_submitted_items_and_all_includes_upcoming(cli, monkeypatch) -> None:
    from bb_sync.core import service

    stats = StatusStats(
        courses=["CSC5010"],
        items=[
            SubmissionItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Project 1 or 2",
                status="submitted",
            ),
            SubmissionItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Midterm Exam",
                status="upcoming",
            ),
        ],
    )
    monkeypatch.setattr(service, "collect_status", lambda _options: stats)

    default = cli(["--json", "status", "--course", "CSC5010"])
    every = cli(["--json", "status", "--course", "CSC5010", "--all"])

    assert json.loads(default.stdout)["total"] == 1
    assert json.loads(every.stdout)["total"] == 2


def _fake_target_closed(message: str = "page closed") -> Exception:
    cls = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )
    return cls(message)


class _GradePage:
    """``scrape_grade_rows`` 的最小假页面。"""

    def __init__(self, *, evaluate_error: Exception | None = None) -> None:
        self.url = "https://bb.cuhk.edu.cn/webapps/gradebook/do/student/viewGrades"
        self.evaluate_error = evaluate_error

    def goto(self, url: str, **kwargs: object):
        class _Resp:
            status = 200

        return _Resp()

    def wait_for_selector(self, *args: object, **kwargs: object) -> None:
        return None

    def evaluate(self, *args: object, **kwargs: object) -> None:
        if self.evaluate_error is not None:
            raise self.evaluate_error

    def wait_for_timeout(self, *args: object, **kwargs: object) -> None:
        return None

    def locator(self, selector: str):
        class _Loc:
            def __init__(self) -> None:
                self.first = self

            def count(self) -> int:
                return 0

        return _Loc()

    def eval_on_selector_all(self, *args: object, **kwargs: object):
        return []


def test_scrape_grade_rows_propagates_target_closed_from_suppressed_evaluate(
    monkeypatch,
) -> None:
    from bb_sync.blackboard import status as status_scraper
    from bb_sync.core.output import Console

    error = _fake_target_closed()
    monkeypatch.setattr("bb_sync.core.status.parse_grade_rows", lambda raw, course: [])
    with pytest.raises(Exception) as got:
        status_scraper.scrape_grade_rows(
            _GradePage(evaluate_error=error),  # type: ignore[arg-type]
            _course(),
            Console(quiet=True),
        )
    assert got.value is error

    # 筛选脚本执行失败不影响后续表格读取。
    items = status_scraper.scrape_grade_rows(
        _GradePage(evaluate_error=PWError("filter failed")),  # type: ignore[arg-type]
        _course(),
        Console(quiet=True),
    )
    assert items == []


def test_grade_http_failure_and_expired_login() -> None:
    from bb_sync.blackboard.status import scrape_grade_rows
    from bb_sync.core.output import Console

    page = Mock(url="https://bb.cuhk.edu.cn/webapps/gradebook/do/student/viewGrades")
    page.goto.return_value.status = 503
    with pytest.raises(NetworkError, match="HTTP 503"):
        scrape_grade_rows(page, _course(), Console(quiet=True))
    page.url = "https://bb.cuhk.edu.cn/webapps/login/"
    with pytest.raises(AuthError):
        scrape_grade_rows(page, _course(), Console(quiet=True))


def test_status_filter_propagates_internal_error() -> None:
    from bb_sync.blackboard.status import scrape_grade_rows
    from bb_sync.core.output import Console

    with pytest.raises(RuntimeError, match="内部故障"):
        scrape_grade_rows(
            _GradePage(evaluate_error=RuntimeError("内部故障")),  # type: ignore[arg-type]
            _course(),
            Console(quiet=True),
        )


def test_bad_receipt_url_does_not_hide_other_files() -> None:
    anchors = [
        {"href": "http://[bad"},
        {"href": "/webapps/assignment/download?fileName=report.pdf"},
    ]
    assert status_core.parse_submission_files(anchors) == ("report.pdf",)


def test_collect_area_links_propagates_target_closed_and_swallows_ordinary() -> None:
    from bb_sync.blackboard.status import _collect_area_links

    error = _fake_target_closed()

    class _Page:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def goto(self, url: str, **kwargs: object):
            raise self.exc

    with pytest.raises(Exception) as got:
        _collect_area_links(
            _Page(error),  # type: ignore[arg-type]
            "https://bb/area",
            1,
            2,
            set(),
            [],
            set(),
        )
    assert got.value is error

    _collect_area_links(
        _Page(PWError("ordinary")),  # type: ignore[arg-type]
        "https://bb/area",
        1,
        2,
        set(),
        [],
        set(),
    )


def test_scrape_assignment_links_propagates_target_closed(monkeypatch) -> None:
    from bb_sync.blackboard import status as status_scraper
    from bb_sync.core.output import Console

    error = _fake_target_closed()
    monkeypatch.setattr(
        status_scraper.content,
        "collect_menu_links",
        lambda page, course: (_ for _ in ()).throw(error),
    )
    with pytest.raises(Exception) as got:
        status_scraper.scrape_assignment_links(
            object(),  # type: ignore[arg-type]
            _course(),
            Console(quiet=True),
        )
    assert got.value is error

    monkeypatch.setattr(
        status_scraper.content,
        "collect_menu_links",
        lambda page, course: (_ for _ in ()).throw(NetworkError("structure changed")),
    )
    assert (
        status_scraper.scrape_assignment_links(
            object(),  # type: ignore[arg-type]
            _course(),
            Console(quiet=True),
        )
        == []
    )


def test_enrich_receipt_propagates_target_closed_from_submitter_body_text() -> None:
    from bb_sync.blackboard.models import AssignmentLink, SubmissionItem
    from bb_sync.blackboard.status import enrich_receipt
    from bb_sync.core.output import Console

    error = _fake_target_closed()

    class _Page:
        url = "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?mode=view"

        def goto(self, url: str, **kwargs: object) -> None:
            return None

        def wait_for_timeout(self, *args: object, **kwargs: object) -> None:
            return None

        def inner_text(self, selector: str) -> str:
            raise error

    item = SubmissionItem(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        title="Homework 1",
        status="submitted",
    )
    link = AssignmentLink("Homework 1", "https://bb/x", "_691169_1")
    with pytest.raises(Exception) as got:
        enrich_receipt(
            _Page(),  # type: ignore[arg-type]
            _course(),
            item,
            link,
            Console(quiet=True),
        )
    assert got.value is error


def test_scrape_course_status_propagates_target_closed_per_item(monkeypatch) -> None:
    from bb_sync.blackboard import status as status_scraper
    from bb_sync.blackboard.models import AssignmentLink, SubmissionItem
    from bb_sync.core.output import Console

    error = _fake_target_closed()
    item = SubmissionItem(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        title="Homework 1",
        status="submitted",
    )
    link = AssignmentLink("Homework 1", "https://bb/x", "_691169_1")
    monkeypatch.setattr(status_scraper, "scrape_grade_rows", lambda *args: [item])
    monkeypatch.setattr(status_scraper, "scrape_assignment_links", lambda *args: [link])
    monkeypatch.setattr(
        status_scraper, "enrich_receipt", lambda *args: (_ for _ in ()).throw(error)
    )
    with pytest.raises(Exception) as got:
        status_scraper.scrape_course_status(
            object(),  # type: ignore[arg-type]
            _course(),
            Console(quiet=True),
        )
    assert got.value is error
