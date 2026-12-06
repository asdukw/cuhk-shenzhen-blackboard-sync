"""``bb-sync submit`` 的离线测试：URL 解析、默认预览、参数校验。

全部离线：不启动浏览器、不访问站点；真正的提交动作在 ``--yes`` 分支里被
monkeypatch 替换掉，只验证命令层把参数正确交给 service。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bb_sync.blackboard import submitter
from bb_sync.core.errors import UsageError

UPLOAD_URL = (
    "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment"
    "?content_id=_691169_1&course_id=_18482_1&group_id=&mode=view"
)


def test_parse_assignment_url_extracts_ids() -> None:
    target = submitter.parse_assignment_url(UPLOAD_URL)
    assert target.course_id == "_18482_1"
    assert target.content_id == "_691169_1"
    assert "content_id=_691169_1" in target.upload_url
    assert "course_id=_18482_1" in target.upload_url


def test_parse_assignment_url_tolerates_extra_query() -> None:
    url = UPLOAD_URL + "&sortBy=DESC&attempt=2"
    target = submitter.parse_assignment_url(url)
    assert target.content_id == "_691169_1"


def test_parse_assignment_url_rejects_foreign_host() -> None:
    with pytest.raises(UsageError):
        submitter.parse_assignment_url("https://example.com/?course_id=_1_1&content_id=_2_1")


def test_parse_assignment_url_requires_both_ids() -> None:
    with pytest.raises(UsageError):
        submitter.parse_assignment_url("https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment")


def test_build_target_rejects_bad_id() -> None:
    with pytest.raises(UsageError):
        submitter.build_target("18482", "_691169_1")


def test_build_target_roundtrip() -> None:
    target = submitter.build_target("_18482_1", "_691169_1")
    assert submitter.parse_assignment_url(target.upload_url) == target


def test_resolve_files_reports_missing(tmp_path: Path) -> None:
    with pytest.raises(Exception) as excinfo:
        submitter.resolve_files([str(tmp_path / "nope.zip")])
    assert "文件不存在" in str(excinfo.value)


class _FakePage:
    """只实现提交历史检测需要的最小页面接口。"""

    def __init__(self, url: str, body: str) -> None:
        self.url = url
        self._body = body

    def inner_text(self, _selector: str) -> str:
        return self._body


def test_existing_submission_reads_history_time() -> None:
    page = _FakePage(
        "https://bb.cuhk.edu.cn/webapps/assignment/reviewSubmission?mode=view",
        "Review Submission History: Project 4\nATTEMPT\n12/6/26 9:10 PM\nSUBMISSION",
    )
    assert submitter.existing_submission(page) == "12/6/26 9:10 PM"  # type: ignore[arg-type]


def test_existing_submission_none_on_upload_page() -> None:
    page = _FakePage(
        "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?mode=view",
        "Assignment Instructions\nAttach Files\nSubmit",
    )
    assert submitter.existing_submission(page) is None  # type: ignore[arg-type]


def test_submit_preview_does_not_touch_service(cli, tmp_path: Path, monkeypatch) -> None:
    """不加 --yes 时只打印计划，绝不能调用提交服务。"""
    from bb_sync.core import service

    upload = tmp_path / "proj4.zip"
    upload.write_bytes(b"PK\x03\x04demo")

    def _boom(options):  # pragma: no cover - 被调用即失败
        raise AssertionError("预览模式不应调用提交服务")

    monkeypatch.setattr(service, "submit_assignment", _boom)
    result = cli(["submit", "--url", UPLOAD_URL, "--file", str(upload)])

    assert result.exit_code == 0
    assert "proj4.zip" in result.stderr
    assert "--yes" in result.stderr


def test_submit_yes_calls_service_and_emits_json(cli, tmp_path: Path, monkeypatch) -> None:
    from bb_sync.core import service

    upload = tmp_path / "proj4.zip"
    upload.write_bytes(b"PK\x03\x04demo")
    target = submitter.build_target("_18482_1", "_691169_1")
    captured: dict[str, service.SubmitOptions] = {}

    def _fake(options: service.SubmitOptions) -> submitter.SubmitResult:
        captured["options"] = options
        return submitter.SubmitResult(
            target=options.target,
            files=options.files,
            page_url="https://bb.cuhk.edu.cn/reviewSubmission",
            message="Submission receipt",
        )

    monkeypatch.setattr(service, "submit_assignment", _fake)
    result = cli(
        ["--json", "submit", "--url", UPLOAD_URL, "--file", str(upload), "--yes", "--comment", "hi"]
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["submitted"] is True
    assert payload["course_id"] == "_18482_1"
    assert payload["files"] == [str(upload)]
    options = captured["options"]
    assert options.target == target
    assert options.comment == "hi"


def test_submit_requires_target(cli, tmp_path: Path) -> None:
    upload = tmp_path / "proj4.zip"
    upload.write_bytes(b"demo")
    result = cli(["submit", "--file", str(upload), "--yes"])
    assert result.exit_code == 2
    assert "--url" in result.stderr


def test_submit_rejects_url_with_ids(cli, tmp_path: Path) -> None:
    upload = tmp_path / "proj4.zip"
    upload.write_bytes(b"demo")
    result = cli(
        [
            "submit",
            "--url",
            UPLOAD_URL,
            "--course",
            "_18482_1",
            "--content",
            "_691169_1",
            "--file",
            str(upload),
        ]
    )
    assert result.exit_code == 2


def test_submit_missing_file_exits_six(cli, tmp_path: Path) -> None:
    result = cli(["submit", "--url", UPLOAD_URL, "--file", str(tmp_path / "nope.zip"), "--yes"])
    assert result.exit_code == 6
