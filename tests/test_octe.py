"""OCTE 评教模块全量离线测试。

覆盖：
1. 冷启动与延迟导入防线（``import bb_sync.octe.survey`` 不得加载 playwright / pydantic）
2. ``SurveyProfile``、``build_answer``、``build_payload`` 纯逻辑与边界题型
3. ``CteClient`` 的错误语义、可操作 ``hint`` 与 ``TargetClosedError`` 传播
4. ``octe/service.py`` 编排流程（全量 / 筛选 / 干跑 / 多教师 / ``composite_list`` / 部分失败）
5. ``commands/cte.py`` CLI 契约（退出码、``--json`` 结构、非法参数退出码 2）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.core.errors import BbSyncError, UsageError
from bb_sync.core.output import Console
from bb_sync.octe import client as octe_client
from bb_sync.octe import service as octe_service
from bb_sync.octe.client import CteClient, CteError
from bb_sync.octe.service import (
    CteItemResult,
    CteOptions,
    CteResult,
    evaluate_pending,
    run_cte,
)
from bb_sync.octe.survey import SurveyProfile, build_answer, build_payload


def _fake_target_closed(
    message: str = "Target page, context or browser has been closed",
) -> PWError:
    """构造与 Playwright 一致的 TargetClosedError（无需启动真实浏览器）。"""
    cls = type(
        "TargetClosedError",
        (PWError,),
        {"__module__": "playwright._impl._errors"},
    )
    return cls(message)


# ---------------------------------------------------------------- 冷启动 / 延迟导入


def test_import_octe_survey_does_not_load_playwright_or_pydantic(tmp_path: Path) -> None:
    """在干净子进程中导入 ``bb_sync.octe.survey`` 不得拖入 playwright 或 pydantic。"""
    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import sys\n"
        "import bb_sync.octe\n"
        "import bb_sync.octe.survey\n"
        "bad = sorted(\n"
        "    {m.split('.')[0] for m in sys.modules}\n"
        "    & {'playwright', 'pydantic'}\n"
        ")\n"
        "print(','.join(bad))\n"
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


def test_octe_package_is_lightweight_and_client_drops_dead_code() -> None:
    """``octe/__init__.py`` 不急切导出 ``CteClient``，``client.py`` 不残留 ``_unwrap``。"""
    import bb_sync.octe as octe_pkg

    assert octe_pkg.__all__ == []
    assert not hasattr(octe_client, "_unwrap")


# ---------------------------------------------------------------- SurveyProfile


def test_survey_profile_dataclass_and_question_mapping() -> None:
    """``SurveyProfile`` 是标准 dataclass，支持全量背景题映射与字典序列化。"""
    profile = SurveyProfile(
        school="SSE",
        level="Undergraduate",
        year="Year 3",
        course_type="Major Elective",
        gender="Female",
        language="Putonghua",
        attendance="71-90%",
        hours_per_week="4-7",
        expected_grade="A-",
        workload="2",
        difficulty="2",
        comment="Great course!",
    )
    assert is_dataclass(profile)
    assert asdict(profile) == profile.as_dict()
    assert profile.for_question("b1") == "SSE"
    assert profile.for_question("b2") == "Undergraduate"
    assert profile.for_question("b3") == "Year 3"
    assert profile.for_question("b4") == "Major Elective"
    assert profile.for_question("b5") == "Female"
    assert profile.for_question("b6") == "Putonghua"
    assert profile.for_question("be1") == "71-90%"
    assert profile.for_question("bp1") == "71-90%"
    assert profile.for_question("bo1") == "71-90%"
    assert profile.for_question("b7") == "4-7"
    assert profile.for_question("b8") == "A-"
    assert profile.for_question("q12a") == "2"
    assert profile.for_question("q14a") == "2"
    assert profile.for_question("q1") is None
    assert profile.for_question("unknown") is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"school": ""},
        {"school": "   "},
        {"gender": ""},
        {"workload": "3"},
        {"difficulty": "0"},
        {"school": 123},
        {"comment": 456},
    ],
)
def test_survey_profile_rejects_invalid_fields(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        SurveyProfile(**kwargs)


def test_survey_profile_allows_empty_comment() -> None:
    profile = SurveyProfile(comment="")
    assert profile.comment == ""


# ---------------------------------------------------------------- build_answer / build_payload


def test_build_answer_handles_all_question_types_and_edge_cases() -> None:
    """覆盖 radio（背景/量表/特殊题/回退）、checkbox、dropdown、textarea 与边界题型。"""
    profile = SurveyProfile(school="SDS", workload="2", difficulty="1", comment="很清晰")
    questions: list[dict[str, Any]] = [
        {"type": "text", "name": "intro"},
        {"type": "image", "name": "banner"},
        {"type": "radio", "name": ""},
        {"type": "radio"},
        {
            "type": "radio",
            "name": "b1",
            "options": [{"value": "SSE"}, {"value": "SDS"}],
        },
        {
            # 预设值不在选项列表时回退到首项
            "type": "radio",
            "name": "b2",
            "options": [{"value": "Doctoral"}, {"value": "Visiting"}],
        },
        {
            "type": "radio",
            "name": "q1",
            "options": [{"value": i} for i in range(1, 7)],
        },
        {
            "type": "radio",
            "name": "q18",
            "options": [{"value": "1"}, {"value": "6"}],
        },
        {
            # 特殊题 q12a / q14a 按 profile.workload / difficulty，而非 satisfaction
            "type": "radio",
            "name": "q12a",
            "options": [{"value": "1"}, {"value": "2"}],
        },
        {
            "type": "radio",
            "name": "q14a",
            "options": [{"value": "1"}, {"value": "2"}],
        },
        {
            # 特殊题预设值不在选项中时回退首项，不填 satisfaction
            "type": "radio",
            "name": "q12a",
            "options": [{"value": "9"}],
        },
        {
            "type": "radio",
            "name": "empty_radio",
            "options": [],
        },
        {
            "type": "checkbox",
            "name": "cb_na",
            "options": [{"value": "A"}, {"value": "N/A"}],
        },
        {
            "type": "checkbox",
            "name": "cb_first",
            "options": [{"value": "Opt1"}, {"value": "Opt2"}],
        },
        {
            "type": "checkbox",
            "name": "cb_empty",
            "options": None,
        },
        {
            "type": "dropdown",
            "name": "dd_pick",
            "options": [{"value": None}, {"value": "FirstValid"}, {"value": "Second"}],
        },
        {
            "type": "dropdown",
            "name": "dd_empty",
            "options": [],
        },
        {"type": "textarea", "name": "q19"},
        {"type": "composite_list", "name": "teacherInfo"},
        {"type": "unknown_widget", "name": "ignored"},
    ]

    answers = build_answer(questions, profile, satisfaction="5")

    assert "intro" not in answers
    assert "banner" not in answers
    assert "teacherInfo" not in answers
    assert "ignored" not in answers
    assert answers["b1"] == "SDS"
    assert answers["b2"] == "Doctoral"
    assert answers["q1"] == "5"
    assert answers["q18"] == "5"
    # 第二个 q12a 覆盖了第一个，因 "2" 不在 ["9"] 中，回退首项 "9"
    assert answers["q12a"] == "9"
    assert answers["q14a"] == "1"
    assert answers["empty_radio"] == ""
    assert answers["cb_na"] == ["N/A"]
    assert answers["cb_first"] == ["Opt1"]
    assert answers["cb_empty"] == []
    assert answers["dd_pick"] == "FirstValid"
    assert answers["dd_empty"] == ""
    assert answers["q19"] == "很清晰"


def test_build_answer_special_workload_uses_profile_value() -> None:
    profile = SurveyProfile(workload="2", difficulty="2")
    questions = [
        {"type": "radio", "name": "q12a", "options": [{"value": "1"}, {"value": "2"}]},
        {"type": "radio", "name": "q14a", "options": [{"value": "1"}, {"value": "2"}]},
    ]
    assert build_answer(questions, profile, satisfaction="6") == {"q12a": "2", "q14a": "2"}


def test_build_payload_with_and_without_teacher_info() -> None:
    item = {"id": "qid-100", "configId": "cfg-1"}
    config = {
        "configId": "cfg-1",
        "subjectNo": "MDS5122",
        "subjectName": "数据挖掘",
        "term": "2026-27 Term 1",
        "teachers": "张三,Alice",
        "section": "L01",
        "extraIgnored": "nope",
    }
    answers = {"b1": "SDS", "q1": "6"}

    plain = build_payload(item, config, answers)
    assert plain["questionId"] == "qid-100"
    assert plain["configId"] == "cfg-1"
    assert plain["teachers"] == "张三,Alice"
    assert "extraIgnored" not in plain
    assert "teacherInfo" not in plain
    assert "数据挖掘" in plain["jsonData"]
    assert json.loads(plain["jsonData"]) == {
        "configId": "cfg-1",
        "subjectNo": "MDS5122",
        "subjectName": "数据挖掘",
        "term": "2026-27 Term 1",
        "teachers": "张三,Alice",
        "section": "L01",
        "questionId": "qid-100",
        "b1": "SDS",
        "q1": "6",
    }

    teacher_info = {
        "data": [
            {"instrNameZhs": "张三", "comments": "很好"},
            {"instrNameEng": "Alice", "comments": ""},
        ]
    }
    with_teachers = build_payload(item, config, answers, teacher_info=teacher_info)
    assert "张三" in with_teachers["teacherInfo"]
    assert json.loads(with_teachers["teacherInfo"]) == teacher_info


# ---------------------------------------------------------------- CteClient 错误与断线传播


class _FakeResponse:
    def __init__(
        self,
        *,
        ok: bool = True,
        status: int = 200,
        body: Any = None,
        json_error: Exception | None = None,
    ) -> None:
        self.ok = ok
        self.status = status
        self._body = body
        self._json_error = json_error

    def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._body


class _FakeRequest:
    def __init__(
        self,
        response: _FakeResponse | None = None,
        error: Exception | None = None,
    ) -> None:
        self.response = response or _FakeResponse(body={"code": 0, "data": []})
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def fetch(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"url": url, **kwargs})
        if self.error is not None:
            raise self.error
        return self.response


class _FakePage:
    def __init__(
        self,
        *,
        url: str = "https://octe.cuhk.edu.cn/index",
        token_raw: Any = None,
        goto_error: Exception | None = None,
        eval_error: Exception | None = None,
        request: _FakeRequest | None = None,
    ) -> None:
        self.url = url
        self._token_raw = token_raw
        self._goto_error = goto_error
        self._eval_error = eval_error
        self.request = request or _FakeRequest()

    def goto(self, url: str, **_kwargs: Any) -> None:
        if self._goto_error is not None:
            raise self._goto_error

    def wait_for_timeout(self, _ms: int) -> None:
        return None

    def evaluate(self, _script: str) -> Any:
        if self._eval_error is not None:
            raise self._eval_error
        return self._token_raw


def _encoded_token(token: str = "tok-xyz") -> str:
    return json.dumps({"v": json.dumps(token)})


def test_client_open_and_request_success() -> None:
    req = _FakeRequest(
        response=_FakeResponse(body={"code": 0, "data": [{"id": "1", "subjectNo": "MDS5122"}]})
    )
    page = _FakePage(token_raw=_encoded_token("secret-token"), request=req)
    client = CteClient(page, Console(quiet=True))  # type: ignore[arg-type]

    client.open()
    items = client.list_pending()

    assert items == [{"id": "1", "subjectNo": "MDS5122"}]
    assert len(req.calls) == 1
    assert req.calls[0]["headers"] == {"Authorization": "Bearer secret-token"}
    assert req.calls[0]["params"] == {"sf_request_type": "ajax"}


def test_client_errors_always_include_actionable_hint() -> None:
    console = Console(quiet=True)

    # 1. 重定向离开 OCTE
    redirected = _FakePage(url="https://sts.cuhk.edu.cn/adfs/ls/")
    with pytest.raises(CteError) as exc:
        CteClient(redirected, console).open()  # type: ignore[arg-type]
    assert exc.value.hint

    # 2. goto 遇普通 Playwright 超时
    goto_timeout = _FakePage(goto_error=PWTimeout("timeout"))
    with pytest.raises(CteError) as exc:
        CteClient(goto_timeout, console).open()  # type: ignore[arg-type]
    assert exc.value.hint

    # 3. 缺少 ACCESS_TOKEN
    no_token = _FakePage(token_raw=None)
    with pytest.raises(CteError) as exc:
        CteClient(no_token, console).open()  # type: ignore[arg-type]
    assert exc.value.hint

    # 4. ACCESS_TOKEN 结构损坏
    bad_token = _FakePage(token_raw="{not-json")
    with pytest.raises(CteError) as exc:
        CteClient(bad_token, console).open()  # type: ignore[arg-type]
    assert exc.value.hint

    # 5. ACCESS_TOKEN 解出非字符串
    non_str_token = _FakePage(token_raw=json.dumps({"v": "123"}))
    with pytest.raises(CteError) as exc:
        CteClient(non_str_token, console).open()  # type: ignore[arg-type]
    assert exc.value.hint

    # 6. evaluate 遇普通 Playwright 异常
    eval_fail = _FakePage(eval_error=PWError("eval failed"))
    with pytest.raises(CteError) as exc:
        CteClient(eval_fail, console).open()  # type: ignore[arg-type]
    assert exc.value.hint

    # 7. fetch 遇普通 Playwright 异常
    fetch_fail = _FakePage(
        token_raw=_encoded_token(),
        request=_FakeRequest(error=PWError("net down")),
    )
    with pytest.raises(CteError) as exc:
        CteClient(fetch_fail, console).list_pending()  # type: ignore[arg-type]
    assert exc.value.hint

    # 8. HTTP 非 2xx
    http_fail = _FakePage(
        token_raw=_encoded_token(),
        request=_FakeRequest(response=_FakeResponse(ok=False, status=401)),
    )
    with pytest.raises(CteError) as exc:
        CteClient(http_fail, console).list_pending()  # type: ignore[arg-type]
    assert "401" in exc.value.message
    assert exc.value.hint

    # 9. 非 JSON 响应
    bad_json = _FakePage(
        token_raw=_encoded_token(),
        request=_FakeRequest(response=_FakeResponse(json_error=ValueError("bad json"))),
    )
    with pytest.raises(CteError) as exc:
        CteClient(bad_json, console).list_pending()  # type: ignore[arg-type]
    assert exc.value.hint

    # 10. 业务码非 0
    biz_fail = _FakePage(
        token_raw=_encoded_token(),
        request=_FakeRequest(response=_FakeResponse(body={"code": 401, "msg": "未登录"})),
    )
    with pytest.raises(CteError) as exc:
        CteClient(biz_fail, console).list_pending()  # type: ignore[arg-type]
    assert "未登录" in exc.value.message
    assert exc.value.hint

    # 11. config_content 返回空数据
    empty_cfg = _FakePage(
        token_raw=_encoded_token(),
        request=_FakeRequest(response=_FakeResponse(body={"code": 0, "data": None})),
    )
    with pytest.raises(CteError) as exc:
        CteClient(empty_cfg, console).config_content("cfg-9")  # type: ignore[arg-type]
    assert exc.value.hint


def test_client_propagates_target_closed_error() -> None:
    """浏览器断线异常不得被包装为 ``CteError``，必须原样向上传播。"""
    console = Console(quiet=True)
    closed = _fake_target_closed()

    with pytest.raises(PWError) as exc_goto:
        CteClient(_FakePage(goto_error=closed), console).open()  # type: ignore[arg-type]
    assert exc_goto.value is closed

    with pytest.raises(PWError) as exc_eval:
        CteClient(_FakePage(eval_error=closed), console).open()  # type: ignore[arg-type]
    assert exc_eval.value is closed

    fetch_closed = _FakePage(token_raw=_encoded_token(), request=_FakeRequest(error=closed))
    with pytest.raises(PWError) as exc_fetch:
        CteClient(fetch_closed, console).list_pending()  # type: ignore[arg-type]
    assert exc_fetch.value is closed

    json_closed = _FakePage(
        token_raw=_encoded_token(),
        request=_FakeRequest(response=_FakeResponse(json_error=closed)),
    )
    with pytest.raises(PWError) as exc_json:
        CteClient(json_closed, console).list_pending()  # type: ignore[arg-type]
    assert exc_json.value is closed


# ---------------------------------------------------------------- octe/service.py 编排


class _FakeCteClient:
    """编排层单测用的内存假客户端。"""

    def __init__(
        self,
        *,
        pending: list[dict[str, Any]],
        configs: dict[str, dict[str, Any]],
        instructors: dict[str, list[dict[str, Any]]] | None = None,
        submit_errors: dict[str, Exception] | None = None,
    ) -> None:
        self._pending = pending
        self._configs = configs
        self._instructors = instructors or {}
        self._submit_errors = submit_errors or {}
        self.submitted_payloads: list[dict[str, Any]] = []
        self.opened = False

    def open(self) -> None:
        self.opened = True

    def list_pending(self) -> list[dict[str, Any]]:
        return list(self._pending)

    def config_content(self, config_id: str) -> dict[str, Any]:
        if config_id not in self._configs:
            raise CteError(f"取不到问卷配置：configId={config_id}", "检查配置")
        return dict(self._configs[config_id])

    def instructors(self, question_id: str, config_id: str) -> list[dict[str, Any]]:
        return list(self._instructors.get(question_id, []))

    def submit(self, payload: dict[str, Any]) -> None:
        qid = str(payload["questionId"])
        if qid in self._submit_errors:
            raise self._submit_errors[qid]
        self.submitted_payloads.append(payload)


def _sample_pending() -> tuple[
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, Any]]],
]:
    pending = [
        {
            "id": "q-1",
            "configId": "c-1",
            "subjectNo": "MDS5122",
            "section": "L01",
            "subjectName": "Data Mining",
            "teachers": "acct_zhang",
        },
        {
            "id": "q-2",
            "configId": "c-2",
            "subjectNo": "CSC5010",
            "section": "T01",
            "subjectName": "AI Seminar",
            "teachers": "acct_a,acct_b",
        },
    ]
    configs = {
        "c-1": {
            "configId": "c-1",
            "subjectNo": "MDS5122",
            "subjectName": "Data Mining",
            "teachers": "acct_zhang",
            "section": "L01",
            "jsonContent": json.dumps(
                [
                    {"type": "radio", "name": "b1", "options": [{"value": "SDS"}]},
                    {"type": "radio", "name": "q1", "options": [{"value": "6"}]},
                ]
            ),
        },
        "c-2": {
            "configId": "c-2",
            "subjectNo": "CSC5010",
            "subjectName": "AI Seminar",
            "teachers": "acct_a,acct_b",
            "section": "T01",
            "jsonContent": json.dumps(
                [
                    {"type": "radio", "name": "q1", "options": [{"value": "6"}]},
                    # 刻意放入同名非 composite_list 题测试 answers.pop("teacherInfo")
                    {"type": "textarea", "name": "teacherInfo"},
                    {"type": "composite_list", "name": "teacherInfo"},
                ]
            ),
        },
    }
    instructors = {
        "q-1": [{"instrNameZhs": "张三", "instrNameEng": "Zhang San"}],
        "q-2": [
            {"instrNameZhs": "李四", "instrNameEng": "Li Si", "comments": "已有评语"},
            {"instrNameZhs": "", "instrNameEng": "Bob Smith"},
        ],
    }
    return pending, configs, instructors


def test_evaluate_pending_submits_all_and_handles_composite_list() -> None:
    pending, configs, instructors = _sample_pending()
    client = _FakeCteClient(pending=pending, configs=configs, instructors=instructors)
    options = CteOptions(profile=SurveyProfile(), console=Console(quiet=True), satisfaction="5")

    result = evaluate_pending(client, options)  # type: ignore[arg-type]

    assert result.pending == 2
    assert result.submitted == 2
    assert result.failed == 0
    assert result.dry_run is False
    assert len(client.submitted_payloads) == 2

    # 第一门课：普通课程，教师名被 SIS 覆盖，无 teacherInfo
    first = client.submitted_payloads[0]
    assert first["teachers"] == "张三"
    assert first["q1"] == "5"
    assert "teacherInfo" not in first

    # 第二门课：多教师 + composite_list，拼接中英文名，生成 teacherInfo 并清掉 jsonData 里的残留
    second = client.submitted_payloads[1]
    assert second["teachers"] == "李四,Bob Smith"
    assert "teacherInfo" not in json.loads(second["jsonData"])
    teacher_info = json.loads(second["teacherInfo"])
    assert teacher_info == {
        "data": [
            {"instrNameZhs": "李四", "instrNameEng": "Li Si", "comments": "已有评语"},
            {"instrNameZhs": "", "instrNameEng": "Bob Smith", "comments": ""},
        ]
    }


def test_evaluate_pending_filters_courses_case_insensitively() -> None:
    pending, configs, instructors = _sample_pending()
    client = _FakeCteClient(pending=pending, configs=configs, instructors=instructors)
    options = CteOptions(
        profile=SurveyProfile(),
        console=Console(quiet=True),
        courses=["mds5122"],
    )

    result = evaluate_pending(client, options)  # type: ignore[arg-type]

    assert result.pending == 1
    assert result.submitted == 1
    assert len(client.submitted_payloads) == 1
    assert client.submitted_payloads[0]["subjectNo"] == "MDS5122"


def test_evaluate_pending_dry_run_skips_submit(capsys) -> None:
    pending, configs, instructors = _sample_pending()
    client = _FakeCteClient(pending=pending, configs=configs, instructors=instructors)
    options = CteOptions(
        profile=SurveyProfile(),
        console=Console(quiet=False),
        courses=["MDS5122"],
        dry_run=True,
    )

    result = evaluate_pending(client, options)  # type: ignore[arg-type]

    assert result.pending == 1
    assert result.submitted == 0
    assert result.failed == 0
    assert result.items[0].status == "preview"
    assert client.submitted_payloads == []
    captured = capsys.readouterr()
    assert "[预览]" in captured.err
    assert "MDS5122" in captured.err


def test_evaluate_pending_handles_empty_list() -> None:
    client = _FakeCteClient(pending=[], configs={})
    options = CteOptions(profile=SurveyProfile(), console=Console(quiet=True))

    result = evaluate_pending(client, options)  # type: ignore[arg-type]

    assert result.pending == 0
    assert result.submitted == 0
    assert result.failed == 0
    assert result.as_dict() == {"pending": 0, "submitted": 0, "failed": 0, "items": []}


def test_evaluate_pending_collects_partial_failures_without_aborting() -> None:
    pending, configs, instructors = _sample_pending()
    client = _FakeCteClient(
        pending=pending,
        configs=configs,
        instructors=instructors,
        submit_errors={"q-1": CteError("提交超时", "稍后重试")},
    )
    options = CteOptions(profile=SurveyProfile(), console=Console(quiet=True))

    result = evaluate_pending(client, options)  # type: ignore[arg-type]

    assert result.pending == 2
    assert result.submitted == 1
    assert result.failed == 1
    assert result.items[0].status == "failed"
    assert "提交超时" in result.items[0].error
    assert result.items[1].status == "submitted"
    assert result.as_dict()["items"][0]["error"] == "提交超时"
    assert "error" not in result.as_dict()["items"][1]


def test_evaluate_pending_handles_malformed_json_content_as_course_failure() -> None:
    pending = [
        {
            "id": "q-bad",
            "configId": "c-bad",
            "subjectNo": "ERR1000",
            "section": "L01",
            "subjectName": "Broken",
            "teachers": "t",
        }
    ]
    configs = {"c-bad": {"configId": "c-bad", "jsonContent": "{not-valid-json"}}
    client = _FakeCteClient(pending=pending, configs=configs)
    options = CteOptions(profile=SurveyProfile(), console=Console(quiet=True))

    result = evaluate_pending(client, options)  # type: ignore[arg-type]

    assert result.failed == 1
    assert "JSON 解析失败" in result.items[0].error


def test_evaluate_pending_propagates_target_closed_error() -> None:
    pending, configs, instructors = _sample_pending()
    closed = _fake_target_closed()
    client = _FakeCteClient(
        pending=pending,
        configs=configs,
        instructors=instructors,
        submit_errors={"q-1": closed},
    )
    options = CteOptions(profile=SurveyProfile(), console=Console(quiet=True))

    with pytest.raises(PWError) as exc:
        evaluate_pending(client, options)  # type: ignore[arg-type]
    assert exc.value is closed


def test_run_cte_wires_browser_session_and_client(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[Any, ...]] = []

    class _SessionCtx:
        def __enter__(self) -> object:
            events.append(("session_enter",))
            return object()

        def __exit__(self, *_exc: object) -> bool:
            events.append(("session_exit",))
            return False

    class _PlaywrightCtx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_exc: object) -> bool:
            return False

    class _ConnectCtx:
        def __enter__(self) -> tuple[object, object, object]:
            return (object(), object(), object())

        def __exit__(self, *_exc: object) -> bool:
            return False

    def _fake_session(_console: Console, *, headed: bool, keep_open: bool) -> _SessionCtx:
        events.append(("session_args", headed, keep_open))
        return _SessionCtx()

    fake_client = _FakeCteClient(pending=[], configs={})
    monkeypatch.setattr(octe_service.launcher, "browser_session", _fake_session)
    monkeypatch.setattr(octe_service, "sync_playwright", lambda: _PlaywrightCtx())
    monkeypatch.setattr(octe_service.launcher, "connect", lambda *_a, **_kw: _ConnectCtx())
    monkeypatch.setattr(octe_service, "CteClient", lambda _page, _console: fake_client)

    result = run_cte(
        CteOptions(
            profile=SurveyProfile(),
            console=Console(quiet=True),
            headed=True,
            keep_open=True,
        )
    )

    assert fake_client.opened is True
    assert result.pending == 0
    assert ("session_args", True, True) in events
    assert events.index(("session_enter",)) < events.index(("session_exit",))


def test_cte_options_rejects_invalid_satisfaction() -> None:
    with pytest.raises(UsageError) as exc:
        CteOptions(profile=SurveyProfile(), console=Console(quiet=True), satisfaction="7")
    assert exc.value.exit_code == 2
    assert exc.value.hint


# ---------------------------------------------------------------- commands/cte.py CLI 契约


def test_cte_help_and_module_cleanup(cli) -> None:
    """帮助文本规范，且移除未使用的 ``SUBCOMMAND`` 死代码。"""
    from bb_sync.commands import cte as cte_cmd

    assert not hasattr(cte_cmd, "SUBCOMMAND")
    assert "bb-sync --json cte" in cte_cmd.HELP

    result = cli(["cte", "--help"])
    assert result.exit_code == 0
    for flag in ("--dry-run", "--course", "--satisfaction", "--school", "--keep-open"):
        assert flag in result.stdout


def test_cte_cli_dry_run_and_options_forwarded(cli, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, CteOptions] = {}

    def _fake_run(options: CteOptions) -> CteResult:
        captured["options"] = options
        return CteResult(
            pending=1,
            dry_run=options.dry_run,
            items=[CteItemResult(course="MDS5122-L01 Data Mining（张三）", status="preview")],
        )

    monkeypatch.setattr(octe_service, "run_cte", _fake_run)

    result = cli(
        [
            "--json",
            "cte",
            "--dry-run",
            "--course",
            "MDS5122",
            "--course",
            "CSC5010",
            "--satisfaction",
            "5",
            "--school",
            "SSE",
            "--comment",
            "不错",
            "--headed",
            "--keep-open",
        ]
    )

    assert result.exit_code == 0
    payload = result.json()
    assert payload == {
        "pending": 1,
        "submitted": 0,
        "failed": 0,
        "dry_run": True,
        "items": [{"course": "MDS5122-L01 Data Mining（张三）", "status": "preview"}],
    }
    opts = captured["options"]
    assert opts.dry_run is True
    assert opts.courses == ["MDS5122", "CSC5010"]
    assert opts.satisfaction == "5"
    assert opts.profile.school == "SSE"
    assert opts.profile.comment == "不错"
    assert opts.headed is True
    assert opts.keep_open is True


def test_cte_cli_empty_pending_json_omits_dry_run(cli, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(octe_service, "run_cte", lambda _opts: CteResult(pending=0, dry_run=True))

    result = cli(["--json", "cte", "--dry-run"])

    assert result.exit_code == 0
    assert result.json() == {"pending": 0, "submitted": 0, "failed": 0, "items": []}


@pytest.mark.parametrize(
    "args",
    [
        ["cte", "--school", ""],
        ["cte", "--school", "   "],
        ["cte", "--gender", ""],
        ["cte", "--satisfaction", "7"],
        ["cte", "--satisfaction", "abc"],
    ],
)
def test_cte_cli_invalid_params_exit_two_without_running_service(
    cli, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    """非法背景参数或满意度值返回退出码 2（UsageError），附带修复提示且不启动浏览器。"""
    monkeypatch.setattr(
        octe_service,
        "run_cte",
        lambda _opts: pytest.fail("非法参数不应调用 octe.service.run_cte"),
    )

    result = cli(args)

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "→" in result.stderr
    assert "Traceback" not in result.stderr


def test_cte_cli_partial_failure_emits_json_and_exits_one(
    cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存在失败课程时，``--json`` 先吐完整 JSON 再以退出码 1 结束。"""

    def _fake_run(options: CteOptions) -> CteResult:
        return CteResult(
            pending=2,
            dry_run=options.dry_run,
            items=[
                CteItemResult(course="MDS5122-L01 Data Mining（张三）", status="submitted"),
                CteItemResult(
                    course="CSC5010-T01 AI（李四）",
                    status="failed",
                    error="OCTE 接口超时",
                ),
            ],
        )

    monkeypatch.setattr(octe_service, "run_cte", _fake_run)

    result = cli(["--json", "cte"])

    assert result.exit_code == 1
    assert isinstance(result.exception, BbSyncError)
    payload = result.json()
    assert payload == {
        "pending": 2,
        "submitted": 1,
        "failed": 1,
        "dry_run": False,
        "items": [
            {"course": "MDS5122-L01 Data Mining（张三）", "status": "submitted"},
            {
                "course": "CSC5010-T01 AI（李四）",
                "status": "failed",
                "error": "OCTE 接口超时",
            },
        ],
    }
    assert "1 门课评教失败" in result.stderr
    assert "--headed --keep-open" in result.stderr
