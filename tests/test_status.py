"""``bb-sync status`` 的离线测试：状态解析、文件名提取与 CLI 输出契约。"""

from __future__ import annotations

import json

from bb_sync.blackboard.models import AssignmentLink, Course, StatusStats, SubmissionItem
from bb_sync.core import status as status_core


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
