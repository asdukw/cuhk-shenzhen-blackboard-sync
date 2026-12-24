"""``bb-sync submit`` 的离线测试：URL 解析、默认预览、参数校验。

全部离线：不启动浏览器、不访问站点；真正的提交动作在 ``--yes`` 分支里被
monkeypatch 替换掉，只验证命令层把参数正确交给 service。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bb_sync.blackboard import submitter
from bb_sync.core.errors import BbSyncError, UsageError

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


def test_accept_terms_clicks_visible_agree_button() -> None:
    class _Button:
        clicked = False

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return True

        def click(self) -> None:
            self.clicked = True

    class _Locator:
        def __init__(self, button: _Button) -> None:
            self.first = button

    class _Page:
        def __init__(self) -> None:
            self.button = _Button()
            self.selector = ""

        def locator(self, selector: str) -> _Locator:
            self.selector = selector
            return _Locator(self.button)

        def wait_for_timeout(self, _milliseconds: int) -> None:
            pass

    page = _Page()
    assert submitter._accept_terms_if_needed(page) is True  # type: ignore[arg-type]
    assert page.selector == "#agree_button"
    assert page.button.clicked is True


class _FakeNavigation:
    def __enter__(self) -> _FakeNavigation:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class _StartNewPage:
    def __init__(self) -> None:
        self.events: list[tuple[object, ...]] = []

    def expect_navigation(self, **kwargs: object) -> _FakeNavigation:
        self.events.append(("expect", kwargs.get("wait_until")))
        return _FakeNavigation()

    def click(self, selector: str) -> None:
        self.events.append(("click", selector))

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.events.append(("wait", milliseconds))

    def wait_for_selector(self, selector: str, **kwargs: object) -> None:
        self.events.append(("selector", selector, kwargs.get("state")))


def test_start_new_attempt_clicks_start_new_and_confirms_form(monkeypatch) -> None:
    from bb_sync.core.output import Console

    page = _StartNewPage()
    monkeypatch.setattr(
        submitter,
        "_first_present",
        lambda _page, _selectors: submitter._START_NEW_SELECTORS[0],
    )
    monkeypatch.setattr(
        submitter,
        "_accept_terms_if_needed",
        lambda _page: page.events.append(("terms",)) or True,
    )
    monkeypatch.setattr(submitter, "existing_submission", lambda _page: None)

    submitter._start_new_attempt(page, Console(quiet=True))  # type: ignore[arg-type]

    click_at = page.events.index(("click", submitter._START_NEW_SELECTORS[0]))
    terms_at = page.events.index(("terms",))
    selector_at = page.events.index(("selector", "input[type='file']", "attached"))
    assert click_at < terms_at < selector_at


def test_start_new_attempt_rejects_missing_button(monkeypatch) -> None:
    from bb_sync.core.output import Console

    monkeypatch.setattr(submitter, "_first_present", lambda _page, _selectors: None)
    with pytest.raises(BbSyncError, match="Start New"):
        submitter._start_new_attempt(object(), Console(quiet=True))  # type: ignore[arg-type]


def test_start_new_attempt_rejects_still_on_history(monkeypatch) -> None:
    from bb_sync.core.output import Console

    page = _StartNewPage()
    monkeypatch.setattr(
        submitter,
        "_first_present",
        lambda _page, _selectors: submitter._START_NEW_SELECTORS[0],
    )
    monkeypatch.setattr(submitter, "_accept_terms_if_needed", lambda _page: False)
    monkeypatch.setattr(submitter, "existing_submission", lambda _page: "12/6/26 9:10 PM")

    with pytest.raises(BbSyncError, match="仍停留在提交历史"):
        submitter._start_new_attempt(page, Console(quiet=True))  # type: ignore[arg-type]


class _FlowPage:
    def __init__(self) -> None:
        self.url = UPLOAD_URL
        self.events: list[tuple[object, ...]] = []

    def goto(self, url: str, **kwargs: object) -> None:
        self.events.append(("goto", url, kwargs.get("wait_until")))

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.events.append(("wait", milliseconds))


def test_submit_existing_is_refused_without_resubmit(monkeypatch, tmp_path: Path) -> None:
    from bb_sync.core.output import Console

    page = _FlowPage()
    upload = tmp_path / "revised.pdf"
    upload.write_bytes(b"%PDF")
    monkeypatch.setattr(submitter, "_accept_terms_if_needed", lambda _page: False)
    monkeypatch.setattr(submitter, "existing_submission", lambda _page: "12/6/26 9:10 PM")
    monkeypatch.setattr(
        submitter,
        "_start_new_attempt",
        lambda *_args: pytest.fail("未加 --resubmit 时不应点击 Start New"),
    )

    with pytest.raises(BbSyncError) as excinfo:
        submitter.submit_assignment(
            page,  # type: ignore[arg-type]
            submitter.build_target("_18482_1", "_691169_1"),
            [upload],
            Console(quiet=True),
        )

    assert "--resubmit" in (excinfo.value.hint or "")


def test_submit_resubmit_uses_start_new_then_uploads(monkeypatch, tmp_path: Path) -> None:
    from bb_sync.core.output import Console

    page = _FlowPage()
    upload = tmp_path / "revised.pdf"
    upload.write_bytes(b"%PDF")
    monkeypatch.setattr(submitter, "_accept_terms_if_needed", lambda _page: False)
    monkeypatch.setattr(submitter, "existing_submission", lambda _page: "12/6/26 9:10 PM")
    monkeypatch.setattr(
        submitter, "_start_new_attempt", lambda _page, _console: page.events.append(("start-new",))
    )
    monkeypatch.setattr(
        submitter, "_attach_files", lambda _page, _files: page.events.append(("attach",))
    )
    monkeypatch.setattr(submitter, "_fill_comment", lambda *_args: None)
    monkeypatch.setattr(submitter, "_click_submit", lambda _page: page.events.append(("submit",)))
    monkeypatch.setattr(submitter, "_wait_confirmation", lambda *_args: "Submission receipt")

    result = submitter.submit_assignment(
        page,  # type: ignore[arg-type]
        submitter.build_target("_18482_1", "_691169_1"),
        [upload],
        Console(quiet=True),
        resubmit=True,
    )

    flow = [event[0] for event in page.events if event[0] in {"start-new", "attach", "submit"}]
    assert flow == ["start-new", "attach", "submit"]
    assert result.resubmit is True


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
    assert "普通提交" in result.stderr


def test_submit_resubmit_preview_emits_flag_without_service(
    cli, tmp_path: Path, monkeypatch
) -> None:
    from bb_sync.core import service

    upload = tmp_path / "proj4.zip"
    upload.write_bytes(b"PK\x03\x04demo")
    monkeypatch.setattr(
        service,
        "submit_assignment",
        lambda _options: pytest.fail("预览模式不应调用提交服务"),
    )

    result = cli(["--json", "submit", "--url", UPLOAD_URL, "--file", str(upload), "--resubmit"])

    assert result.exit_code == 0
    payload = result.json()
    assert payload["submitted"] is False
    assert payload["resubmit"] is True
    assert "Start New" in result.stderr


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
    assert options.resubmit is False


def test_submit_resubmit_yes_passes_option_and_emits_json(cli, tmp_path: Path, monkeypatch) -> None:
    from bb_sync.core import service

    upload = tmp_path / "proj4.zip"
    upload.write_bytes(b"PK\x03\x04demo")
    captured: dict[str, service.SubmitOptions] = {}

    def _fake(options: service.SubmitOptions) -> submitter.SubmitResult:
        captured["options"] = options
        return submitter.SubmitResult(
            target=options.target,
            files=options.files,
            page_url="https://bb.cuhk.edu.cn/reviewSubmission",
            message="Submission receipt",
            resubmit=options.resubmit,
        )

    monkeypatch.setattr(service, "submit_assignment", _fake)
    result = cli(
        [
            "--json",
            "submit",
            "--url",
            UPLOAD_URL,
            "--file",
            str(upload),
            "--resubmit",
            "--yes",
        ]
    )

    assert result.exit_code == 0
    assert result.json()["resubmit"] is True
    assert captured["options"].resubmit is True


def test_service_submit_forwards_resubmit(monkeypatch, tmp_path: Path) -> None:
    from bb_sync.core import service
    from bb_sync.core.output import Console

    upload = tmp_path / "proj4.zip"
    upload.write_bytes(b"PK\x03\x04demo")
    captured: dict[str, bool] = {}

    class _NullContext:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_exc: object) -> bool:
            return False

    target = submitter.build_target("_18482_1", "_691169_1")
    monkeypatch.setattr(
        service.launcher,
        "browser_session",
        lambda *_args, **_kwargs: _NullContext(),
    )
    monkeypatch.setattr(service, "sync_playwright", lambda: _NullContext())

    class _ConnectContext:
        def __enter__(self) -> tuple[object, object, object]:
            return (object(), object(), object())

        def __exit__(self, *_exc: object) -> bool:
            return False

    monkeypatch.setattr(
        service.launcher,
        "connect",
        lambda *_args, **_kwargs: _ConnectContext(),
    )
    monkeypatch.setattr(service, "ensure_login", lambda *_args, **_kwargs: None)

    def _fake_submit(
        page: object,
        got_target: submitter.AssignmentTarget,
        files: list[Path],
        console: object,
        *,
        comment: str = "",
        resubmit: bool = False,
    ) -> submitter.SubmitResult:
        captured["resubmit"] = resubmit
        return submitter.SubmitResult(
            target=got_target,
            files=files,
            page_url=target.upload_url,
            message="receipt",
            resubmit=resubmit,
        )

    monkeypatch.setattr(service.submitter, "submit_assignment", _fake_submit)
    result = service.submit_assignment(
        service.SubmitOptions(
            target=target,
            files=[upload],
            console=Console(quiet=True),
            resubmit=True,
        )
    )

    assert captured == {"resubmit": True}
    assert result.resubmit is True


def test_submit_help_documents_resubmit(cli) -> None:
    result = cli(["submit", "--help"])
    assert result.exit_code == 0
    assert "--resubmit" in result.stdout
    assert "Start New" in result.stdout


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


def _fake_target_closed(message: str = "page closed") -> Exception:
    cls = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )
    return cls(message)


def test_submitter_helpers_propagate_target_closed() -> None:
    error = _fake_target_closed()

    class _BoomLocator:
        def __init__(self, exc: Exception | None) -> None:
            self.exc = exc
            self.first = self

        def count(self) -> int:
            if self.exc is not None:
                raise self.exc
            return 0

        def is_visible(self) -> bool:
            return False

    class _Page:
        def __init__(self, exc: Exception | None) -> None:
            self.exc = exc
            self.url = "https://bb.cuhk.edu.cn/"

        def locator(self, selector: str) -> _BoomLocator:
            return _BoomLocator(self.exc)

        def inner_text(self, selector: str) -> str:
            if self.exc is not None:
                raise self.exc
            return ""

    page = _Page(error)
    with pytest.raises(Exception) as got_body:
        submitter._body_text(page)  # type: ignore[arg-type]
    assert got_body.value is error
    with pytest.raises(Exception) as got_first:
        submitter._first_present(page, ("#a",))  # type: ignore[arg-type]
    assert got_first.value is error
    with pytest.raises(Exception) as got_terms:
        submitter._accept_terms_if_needed(page)  # type: ignore[arg-type]
    assert got_terms.value is error

    page_handle = _Page(error)
    page_handle.url = "https://bb.cuhk.edu.cn/webapps/assignment/reviewSubmission"
    with pytest.raises(Exception) as got_existing:
        submitter.existing_submission(page_handle)  # type: ignore[arg-type]
    assert got_existing.value is error

    # 普通局部异常仍按原逻辑吞掉并降级。
    quiet = _Page(RuntimeError("ordinary"))
    assert submitter._body_text(quiet) == ""  # type: ignore[arg-type]
    assert submitter._first_present(quiet, ("#a",)) is None  # type: ignore[arg-type]
    assert submitter._accept_terms_if_needed(quiet) is False  # type: ignore[arg-type]
    quiet.url = "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment"
    assert submitter.existing_submission(quiet) is None  # type: ignore[arg-type]


def test_wait_confirmation_reload_propagates_target_closed() -> None:
    from bb_sync.core.output import Console

    error = _fake_target_closed()

    class _Page:
        def __init__(self, reload_error: Exception) -> None:
            self.reload_error = reload_error
            self.reloads = 0

        def inner_text(self, selector: str) -> str:
            return ""

        def wait_for_timeout(self, *args: object, **kwargs: object) -> None:
            return None

        def reload(self, **kwargs: object) -> None:
            self.reloads += 1
            raise self.reload_error

    page = _Page(error)
    with pytest.raises(Exception) as got:
        submitter._wait_confirmation(page, Console(quiet=True))  # type: ignore[arg-type]
    assert got.value is error
    assert page.reloads == 1

    # 普通刷新失败继续等待，最终仍按原有语义报找不到回执。
    ordinary = _Page(RuntimeError("reload failed"))
    with pytest.raises(BbSyncError, match="没有等到回执页"):
        submitter._wait_confirmation(ordinary, Console(quiet=True))  # type: ignore[arg-type]
    assert ordinary.reloads == 1
