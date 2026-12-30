"""OCTE 离线验收。用模拟客户端隔离浏览器、登录态和不可撤销的提交。"""

from __future__ import annotations

import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.octe.client import CteClient, CteError
from bb_sync.octe.survey import SurveyProfile, build_answer


def _item(number: int) -> dict[str, object]:
    return {
        "id": number,
        "configId": number + 10,
        "subjectNo": f"TEST{number}",
        "section": "L01",
        "subjectName": "模拟课",
        "teachers": "教师",
    }


def _radio(name: str, *values: str) -> dict[str, object]:
    return {"name": name, "type": "radio", "options": [{"value": value} for value in values]}


def _config(config_id: int) -> dict[str, object]:
    questions = [
        _radio("b1", "Other", "SDS"),
        _radio("b5", "Female", "Male"),
        _radio("q1", "5", "6"),
        {"type": "textarea", "name": "comment"},
    ]
    return {
        **_item(config_id - 10),
        "term": "Term 1",
        "termNbr": "2610",
        "templateId": 1,
        "jsonContent": json.dumps(questions),
    }


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Mock:
    # 冷启动测试会移除命令模块，必须在当前用例中取得 CLI 实际使用的模块。
    from bb_sync.browser import launcher
    from bb_sync.commands import cte

    monkeypatch.setattr(
        launcher, "detect_browser", lambda *a, **kw: pytest.fail("评教测试禁止启动浏览器")
    )
    fake = Mock(spec=CteClient)
    fake.list_pending.return_value = [_item(1), _item(2)]
    fake.config_content.side_effect = _config
    fake.instructors.return_value = []
    monkeypatch.setattr(cte, "browser_session", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(cte, "sync_playwright", nullcontext)
    monkeypatch.setattr(cte, "connect", lambda *a: nullcontext((None, None, object())))
    monkeypatch.setattr(cte, "CteClient", lambda *a: fake)
    return fake


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
def test_no_matching_survey_preserves_json_shape(cli, client: Mock, args: list[str]) -> None:
    result = cli(["--json", "cte", "--course", "absent", *args])
    assert result.exit_code == 0, result.stderr
    assert result.json() == {"pending": 0, "submitted": 0, "failed": 0, "items": []}
    client.config_content.assert_not_called()
    client.submit.assert_not_called()
    assert "默认" not in result.stderr


def test_preview_filters_courses_and_never_submits(cli, client: Mock) -> None:
    result = cli(["--json", "cte", "--dry-run", "--course", "test2", "--satisfaction", "5"])
    assert result.exit_code == 0, result.stderr
    assert result.json() == {
        "pending": 1,
        "submitted": 0,
        "failed": 0,
        "dry_run": True,
        "items": [{"course": "TEST2-L01 模拟课（教师）", "status": "preview"}],
    }
    assert "q1 = '5'" in result.stderr
    client.config_content.assert_called_once_with(12)
    client.submit.assert_not_called()


def test_profile_notice_reports_only_used_defaults_before_submit(cli, client: Mock) -> None:
    result = cli(
        ["--json", "cte", "--course", "TEST1", "--gender", "Female", "--comment", "私密评语"]
    )
    assert result.exit_code == 0, result.stderr
    assert result.json() == {
        "pending": 1,
        "submitted": 1,
        "failed": 0,
        "dry_run": False,
        "items": [{"course": "TEST1-L01 模拟课（教师）", "status": "submitted"}],
    }
    assert "默认" in result.stderr and "--school" in result.stderr
    assert "--gender" not in result.stderr and "--level" not in result.stderr
    assert result.stderr.index("--dry-run") < result.stderr.index("已提交")
    assert all(secret not in result.output for secret in ["SDS", "Female", "私密评语"])
    client.submit.assert_called_once()
    payload = client.submit.call_args.args[0]
    assert (payload["b1"], payload["b5"], payload["comment"]) == ("SDS", "Female", "私密评语")


def test_explicit_defaults_do_not_warn(cli, client: Mock) -> None:
    result = cli(["--json", "cte", "--school", "SDS", "--gender", "Male"])
    assert result.exit_code == 0, result.stderr
    assert "默认" not in result.stderr
    assert client.submit.call_count == 2


def test_missing_background_option_is_reported_without_echoing_it(cli, client: Mock) -> None:
    result = cli(["--json", "cte", "--course", "TEST1", "--school", "private-input"])
    assert result.exit_code == 0, result.stderr
    assert "未匹配" in result.stderr and "--school" in result.stderr
    assert "private-input" not in result.output
    assert client.submit.call_args.args[0]["b1"] == "Other"


def test_missing_choices_keep_existing_answer_rules() -> None:
    answers = build_answer(
        [_radio("b1"), _radio("q12a", "1", "2"), _radio("q14a", "1", "2")],
        SurveyProfile(),
        satisfaction="5",
    )
    assert answers == {"b1": "", "q12a": "1", "q14a": "1"}


def test_composite_payload_uses_sis_instructors(cli, client: Mock) -> None:
    client.config_content.side_effect = None
    client.config_content.return_value = {
        **_config(11),
        "jsonContent": json.dumps([{"name": "teacherInfo", "type": "composite_list"}]),
    }
    client.instructors.return_value = [
        {"instrNameZhs": "甲"},
        {"instrNameEng": "B", "comments": "existing"},
    ]
    result = cli(["--json", "cte", "--course", "TEST1"])
    assert result.exit_code == 0, result.stderr
    client.instructors.assert_called_once_with(1, 11)
    payload = client.submit.call_args.args[0]
    assert payload["teachers"] == "甲,B"
    assert json.loads(payload["teacherInfo"]) == {
        "data": [
            {"instrNameZhs": "甲", "comments": ""},
            {"instrNameEng": "B", "comments": "existing"},
        ]
    }
    assert "teacherInfo" not in json.loads(payload["jsonData"])


@pytest.mark.parametrize("quiet", [False, True])
def test_partial_failure_has_no_json_and_reports_completed_courses(
    cli, client: Mock, quiet: bool
) -> None:
    client.submit.side_effect = [None, CteError("拒绝")]
    result = cli(["--json", *(["--quiet"] if quiet else []), "cte"])
    assert result.exit_code == 1 and result.stdout == ""
    assert "已提交 1 门" in result.stderr and "TEST1-L01" in result.stderr
    assert "待核对 1 门" in result.stderr and "TEST2-L01" in result.stderr
    assert "--dry-run" in result.stderr and "重复提交" in result.stderr
    assert client.submit.call_count == 2


def test_preview_failure_does_not_report_any_submissions(cli, client: Mock) -> None:
    client.config_content.side_effect = [_config(11), CteError("不可用")]
    result = cli(["--json", "--quiet", "cte", "--dry-run"])
    assert result.exit_code == 1 and result.stdout == ""
    assert "已预览 1 门" in result.stderr and "TEST1-L01" in result.stderr
    assert "已提交" not in result.stderr
    client.submit.assert_not_called()


def test_interrupted_submission_keeps_summary_without_retry(cli, client: Mock) -> None:
    client.list_pending.return_value = [_item(1), _item(2), _item(3)]
    client.submit.side_effect = [None, PWTimeout("unknown")]
    result = cli(["--json", "--quiet", "cte"])
    assert result.exit_code != 0 and result.stdout == ""
    assert "已提交 1 门" in result.stderr and "TEST1-L01" in result.stderr
    assert (
        "待核对 2 门" in result.stderr
        and "TEST2-L01" in result.stderr
        and "TEST3-L01" in result.stderr
    )
    assert client.submit.call_count == 2


def test_all_failed_has_no_json_or_success_message(cli, client: Mock) -> None:
    client.submit.side_effect = CteError("拒绝")
    result = cli(["--json", "cte"])
    assert result.exit_code == 1 and result.stdout == ""
    assert "已提交 0 门" in result.stderr and "待核对 2 门" in result.stderr
    assert client.submit.call_count == 2


def test_background_notices_use_cli_option_names(cli, client: Mock) -> None:
    questions = [
        _radio("b4", "Major Required"),
        _radio("b7", "8-11"),
        _radio("b8", "A"),
        _radio("bp1", "91-100%"),
        _radio("bo1", "91-100%"),
    ]
    client.config_content.side_effect = None
    client.config_content.return_value = {**_config(11), "jsonContent": json.dumps(questions)}
    result = cli(["--json", "cte", "--course", "TEST1"])
    assert result.exit_code == 0, result.stderr
    assert all(flag in result.stderr for flag in ("--course-type", "--hours", "--grade"))
    assert result.stderr.count("--attendance") == 1
    assert "Major Required" not in result.stderr and "91-100%" not in result.stderr
