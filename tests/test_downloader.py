"""附件命名推断、版本核验、本地修改保护与下载通道断线透传的单元测试。"""

from __future__ import annotations

import asyncio
import io
import os
import time
from pathlib import Path
from typing import Any

import pytest

from bb_sync.core.errors import NetworkError


def _fake_target_closed(
    message: str = "Target page, context or browser has been closed",
) -> Exception:
    """构造与 Playwright 同样模块/类名的断线异常，避免测试必须真实关浏览器。"""
    cls = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )
    return cls(message)


# ---------------------------------------------------------------- 下载推断


def test_sniff_ext_pdf() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"%PDF-1.7 ...") == ".pdf"


def test_sniff_ext_zip_and_office() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"PK\x03\x04rest") == ".zip"
    assert sniff_ext(b"\xd0\xcf\x11\xe0\xa1\xb1") == ".doc"


def test_sniff_ext_notebook_vs_json() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b'{"cells": [], "nbformat": 4}') == ".ipynb"
    assert sniff_ext(b'{"key": "value"}') == ".json"


def test_sniff_ext_gzip_and_unknown() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"\x1f\x8b\x08") == ".gz"
    assert sniff_ext(b"\x00\x01\x02\x03") is None


def test_hw_num_extracts_number() -> None:
    from bb_sync.blackboard.downloader import HW_NUM

    m = HW_NUM.search("Homework 3.pdf")
    assert m is not None and m.group(1) == "3"
    m = HW_NUM.search("hw12 solution")
    assert m is not None and m.group(1) == "12"
    m = HW_NUM.search("DDA5002HW1_Fall26.pdf")
    assert m is not None and m.group(1) == "1"
    m = HW_NUM.search("ProblemSet3.pdf")
    assert m is not None and m.group(1) == "3"
    m = HW_NUM.search("作业2.pdf")
    assert m is not None and m.group(1) == "2"
    assert HW_NUM.search("lecture 1") is None
    # set 出现在单词内部（dataset / reset / subset）不是题号
    assert HW_NUM.search("dataset1.csv") is None
    assert HW_NUM.search("reset2.pdf") is None
    assert HW_NUM.search("subset3.zip") is None


def test_build_index_maps_names_and_sizes(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import SIZE_DEDUP_THRESHOLD, build_index

    (tmp_path / "a.pdf").write_bytes(b"x" * 10)
    big = tmp_path / "big.bin"
    big.write_bytes(b"y" * (SIZE_DEDUP_THRESHOLD + 1))

    index = build_index(tmp_path)
    assert "a.pdf" in index
    assert f"__size__{SIZE_DEDUP_THRESHOLD + 1}.bin" in index
    # 小文件不进体积索引
    assert "__size__10.pdf" not in index


def test_build_index_missing_dir_is_empty(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import build_index

    assert build_index(tmp_path / "nope") == {}


def test_build_index_preserves_rglob_order_for_duplicate_names(tmp_path: Path) -> None:
    """同名文件跨目录时仍按原先 rglob 顺序先到先得，避免索引指向悄然改变。"""
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "a" / "sub").mkdir(parents=True)
    (tmp_path / "b").mkdir()
    (tmp_path / "dup.txt").write_text("root")
    (tmp_path / "a" / "sub" / "dup.txt").write_text("deep")
    (tmp_path / "b" / "dup.txt").write_text("shallow")

    index = build_index(tmp_path)
    expected = next(
        path for path in tmp_path.rglob("*") if path.is_file() and path.name == "dup.txt"
    )
    assert index["dup.txt"] == expected


def test_build_index_prunes_git_and_venv_dirs(tmp_path: Path) -> None:
    """遍历层剪枝 .git/.venv，但保留其他目录（如 .claude）的原有索引语义。"""
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "lectures").mkdir()
    (tmp_path / "lectures" / "ok.pdf").write_bytes(b"x")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "keep.pdf").write_bytes(b"k")
    for dirname in (".git", ".venv"):
        ignored = tmp_path / dirname
        ignored.mkdir()
        (ignored / "ignored.pdf").write_bytes(b"y")
    nested = tmp_path / "lectures" / ".venv"
    nested.mkdir()
    (nested / "nested.pdf").write_bytes(b"z")

    index = build_index(tmp_path)

    assert index["ok.pdf"] == tmp_path / "lectures" / "ok.pdf"
    assert index["keep.pdf"] == tmp_path / ".claude" / "keep.pdf"
    assert "ignored.pdf" not in index
    assert "nested.pdf" not in index


# ---------------------------------------------------------------- 下载（浏览器原生）


class _FakeAPIResponse:
    """Playwright ``APIResponse`` 替身：只需 headers / status / body。"""

    def __init__(
        self, *, body: bytes = b"", headers: dict | None = None, status: int = 200
    ) -> None:
        self._body = body
        self.headers = headers or {}
        self.status = status

    def body(self) -> bytes:
        return self._body


class _FakeRequestContext:
    """Playwright ``APIRequestContext`` 替身：分别配置 HEAD 与 GET 的行为。"""

    def __init__(self, *, head=None, get=None) -> None:
        self._head = head
        self._get = get
        self.calls: list[tuple] = []

    def fetch(self, url: str, method: str = "GET", timeout=None, **kwargs):
        self.calls.append(("fetch", method))
        if isinstance(self._head, Exception):
            raise self._head
        if self._head is None:
            raise RuntimeError("HEAD 不可用")
        return self._head

    def get(self, url: str, timeout=None, headers=None, **kwargs):
        self.calls.append(("get", headers))
        if isinstance(self._get, Exception):
            raise self._get
        if self._get is None:
            raise RuntimeError("GET 不可用")
        return self._get


class _FakeDownload:
    """Playwright ``Download`` 替身：save_as 直接写字节。"""

    def __init__(self, body: bytes, *, failure: str | None = None) -> None:
        self._body = body
        self._failure = failure

    def save_as(self, path: str) -> None:
        Path(path).write_bytes(self._body)

    def failure(self) -> str | None:
        return self._failure


class _FakeDownloadInfo:
    def __init__(self, download) -> None:
        self.value = download


class _ExpectDownload:
    """``page.expect_download(...)`` 返回的上下文管理器替身。"""

    def __init__(self, download) -> None:
        self._download = download

    def __enter__(self) -> _FakeDownloadInfo:
        return _FakeDownloadInfo(self._download)

    def __exit__(self, *exc_info) -> bool:
        return False


class _FakePage:
    """只需要 expect_download / evaluate 两个接口的假 Page。"""

    def __init__(self, *, download=None, error: Exception | None = None) -> None:
        self._download = download
        self._error = error
        self.expect_calls = 0
        self.evaluated: list[str | None] = []

    def expect_download(self, timeout=None):
        self.expect_calls += 1
        if self._error is not None:
            raise self._error
        return _ExpectDownload(self._download)

    def evaluate(self, script: str, arg: str | None = None):
        self.evaluated.append(arg)
        return None


def _file_item(
    name: str,
    *,
    category: str = "lectures",
    url: str = "https://bb.cuhk.edu.cn/bbcswebdav/f",
):
    from bb_sync.blackboard.models import FileItem

    return FileItem(name=name, url=url, category=category)


def _head_response(size: int | None, *, disposition: str | None = None) -> _FakeAPIResponse:
    headers: dict[str, str] = {}
    if size is not None:
        headers["content-length"] = str(size)
    if disposition is not None:
        headers["content-disposition"] = disposition
    return _FakeAPIResponse(headers=headers)


def test_build_index_ignores_part_files(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "done.pdf").write_bytes(b"x")
    (tmp_path / "half.pdf.part").write_bytes(b"y" * 60_000)

    index = build_index(tmp_path)

    assert "done.pdf" in index
    assert not any(path.name.endswith(".part") for path in index.values())


def test_download_skips_existing_without_fetching_body(tmp_path: Path) -> None:
    """已验证过的版本未变化时，下一轮只做 HEAD 就跳过。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nverified lecture\n"
    head = _head_response(len(body))
    head.headers["etag"] = '"version-1"'
    request = _FakeRequestContext(head=head)
    first_page = _FakePage(download=_FakeDownload(body))
    first_session = DownloadSession(first_page, request)
    first_status, _ = first_session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    assert first_status == "downloaded"
    request.calls.clear()

    page = _FakePage(download=_FakeDownload(b"should-not-be-used"))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)

    assert (status, name) == ("exists", "Topic1.pdf")
    assert page.expect_calls == 0
    assert page.evaluated == []
    assert [call[0] for call in request.calls] == ["fetch"]


def test_download_adopts_existing_same_content_file(tmp_path: Path) -> None:
    """没有版本记录的既有文件，内容与远端一致时接管并写入版本记录。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nsame content\n"
    target = tmp_path / "lectures" / "Topic1.pdf"
    target.parent.mkdir()
    target.write_bytes(body)
    head = _head_response(len(body))
    head.headers["etag"] = '"v1"'
    get = _FakeAPIResponse(headers={"etag": '"v1"'})
    request = _FakeRequestContext(head=head, get=get)
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)

    assert (status, name) == ("exists", "Topic1.pdf")
    assert target.read_bytes() == body
    assert page.expect_calls == 1
    request.calls.clear()
    page2 = _FakePage(download=_FakeDownload(b"unused"))
    status2, name2 = DownloadSession(page2, request).download_item(
        _file_item("Topic1.pdf"), tmp_path, dry_run=False
    )
    assert (status2, name2) == ("exists", "Topic1.pdf")
    assert page2.expect_calls == 0
    assert [call[0] for call in request.calls] == ["fetch"]


@pytest.mark.parametrize("use_index", [False, True])
def test_download_replaces_changed_same_name_file(tmp_path: Path, use_index: bool) -> None:
    """老师用同名文件更新课件时，完整下载新版本后才替换本地旧文件。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nold lecture\n"
    new_body = b"%PDF-1.7\nexpanded lecture\n" + b"new page\n" * 80
    old_head = _head_response(len(old_body))
    old_head.headers["etag"] = '"v1"'
    first_session = DownloadSession(
        _FakePage(download=_FakeDownload(old_body)), _FakeRequestContext(head=old_head)
    )
    first_status, _ = first_session.download_item(
        _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False
    )
    assert first_status == "downloaded"
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    index = build_index(tmp_path) if use_index else None

    class ReplacementDownload(_FakeDownload):
        def save_as(self, path: str) -> None:
            assert target.read_bytes() == old_body
            super().save_as(path)
            assert target.read_bytes() == old_body

    new_head = _head_response(len(new_body))
    new_head.headers["etag"] = '"v2"'
    request = _FakeRequestContext(head=new_head)
    page = _FakePage(download=ReplacementDownload(new_body))
    session = DownloadSession(page, request)

    status, _ = session.download_item(
        _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=index
    )

    assert status == "downloaded"
    assert target.read_bytes() == new_body
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.parametrize(
    ("validator", "old_value", "new_value"),
    [
        ("etag", '"version-1"', '"version-2"'),
        (
            "last-modified",
            "Mon, 30 Nov 2026 08:00:00 GMT",
            "Fri, 04 Dec 2026 08:00:00 GMT",
        ),
    ],
)
def test_download_replaces_same_size_file_when_validator_changes(
    tmp_path: Path, validator: str, old_value: str, new_value: str
) -> None:
    """远端版本标识变化时，即使文件大小相同也更新到新内容。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nlecture version A\n"
    new_body = b"%PDF-1.7\nlecture version B\n"
    first_head = _head_response(len(old_body))
    first_head.headers[validator] = old_value
    first_session = DownloadSession(
        _FakePage(download=_FakeDownload(old_body)), _FakeRequestContext(head=first_head)
    )
    first_session.download_item(_file_item("TOPIC 10.pdf"), tmp_path, dry_run=False)
    updated_head = _head_response(len(new_body))
    updated_head.headers[validator] = new_value
    updated_session = DownloadSession(
        _FakePage(download=_FakeDownload(new_body)), _FakeRequestContext(head=updated_head)
    )

    status, _ = updated_session.download_item(
        _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
    )

    assert status == "downloaded"
    assert (tmp_path / "lectures" / "TOPIC 10.pdf").read_bytes() == new_body


def test_download_preserves_unrecorded_existing_file(tmp_path: Path) -> None:
    """升级前没有版本记录的同名文件内容不同时，保留原文件并另存远端版本。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nlecture version A\n"
    new_body = b"%PDF-1.7\nlecture version B\n"
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    target.parent.mkdir()
    target.write_bytes(old_body)
    head = _head_response(len(new_body))
    head.headers["etag"] = '"current-version"'
    page = _FakePage(download=_FakeDownload(new_body))
    session = DownloadSession(page, _FakeRequestContext(head=head))

    status, name = session.download_item(
        _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
    )

    assert status == "downloaded"
    assert name != "TOPIC 10.pdf"
    assert target.read_bytes() == old_body
    assert (tmp_path / "lectures" / name).read_bytes() == new_body


def test_download_failed_same_name_update_preserves_old_file(tmp_path: Path) -> None:
    """同名课件的新版本未下载完整时，保留旧文件并允许下一轮重试。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nold lecture\n"
    new_body = b"%PDF-1.7\nexpanded lecture\n" + b"new page\n" * 80
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(head=_head_response(len(new_body)))
    page = _FakePage(download=_FakeDownload(new_body[:30]))
    session = DownloadSession(page, request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.parametrize(
    ("status_code", "content_type", "body"),
    [
        (404, "application/pdf", b"%PDF-1.7\nmissing remote file\n"),
        (200, "text/html", b"<!doctype html><html>Login required</html>"),
        (200, "text/html", b"\xef\xbb\xbf<!doctype html><html>Login required</html>"),
    ],
)
def test_download_failed_update_response_preserves_old_file(
    tmp_path: Path, status_code: int, content_type: str, body: bytes
) -> None:
    """错误响应或登录网页不能覆盖已有的课件。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nold lecture\n"
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(
        head=_head_response(len(body)),
        get=_FakeAPIResponse(status=status_code, headers={"content-type": content_type}, body=body),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


def test_download_login_html_preserves_extensionless_file(tmp_path: Path) -> None:
    """HEAD 失效且附件没有扩展名时，登录网页也不能替换已有二进制文件。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"Rar!\x1a\x07\x01\x00old archive"
    target = tmp_path / "lectures" / "Supplementary File"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(
        head=_FakeAPIResponse(status=401),
        get=_FakeAPIResponse(
            status=200,
            headers={"content-type": "text/html"},
            body=b"<!doctype html><html>Login required</html>",
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("Supplementary File"),
            tmp_path,
            dry_run=False,
            index=build_index(tmp_path),
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


def test_download_login_html_preserves_text_attachment(tmp_path: Path) -> None:
    """HEAD 失效且 GET 返回登录网页时，.csv 等文本附件也不能被覆盖。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"name,score\nalice,90\n"
    target = tmp_path / "lectures" / "scores.csv"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(
        head=_FakeAPIResponse(status=401),
        get=_FakeAPIResponse(
            status=200,
            headers={"content-type": "text/html"},
            body=b"<!doctype html><html><body>Login required</body></html>",
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("scores.csv"), tmp_path, dry_run=False, index=build_index(tmp_path)
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


def test_download_allows_normal_html_courseware(tmp_path: Path) -> None:
    """正常的 HTML 课件不应被误判成登录页。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"<!doctype html><html><body>Week 1 notes</body></html>"
    head = _head_response(len(body))
    head.headers["content-type"] = "text/html"
    request = _FakeRequestContext(head=head)
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("slides.html"), tmp_path, dry_run=False)

    assert (status, name) == ("downloaded", "slides.html")
    assert (tmp_path / "lectures" / "slides.html").read_bytes() == body


def test_download_locked_update_preserves_old_file_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧课件被占用时报告可重试的下载错误，解除占用后仍能更新。"""
    from bb_sync.blackboard import downloader

    old_body = b"%PDF-1.7\nold lecture\n"
    new_body = b"%PDF-1.7\nexpanded lecture\n" + b"new page\n" * 80
    old_head = _head_response(len(old_body))
    old_head.headers["etag"] = '"version-1"'
    first_session = downloader.DownloadSession(
        _FakePage(download=_FakeDownload(old_body)), _FakeRequestContext(head=old_head)
    )
    first_session.download_item(_file_item("TOPIC 10.pdf"), tmp_path, dry_run=False)
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    new_head = _head_response(len(new_body))
    new_head.headers["etag"] = '"version-2"'
    page = _FakePage(download=_FakeDownload(new_body))
    session = downloader.DownloadSession(page, _FakeRequestContext(head=new_head))
    original_replace = downloader.os.replace

    def replace_with_locked_target(source: str | Path, destination: str | Path) -> None:
        if Path(destination) == target:
            raise PermissionError("课件正被其他程序占用")
        original_replace(source, destination)

    with monkeypatch.context() as locked:
        locked.setattr(downloader.os, "replace", replace_with_locked_target)
        with pytest.raises(NetworkError):
            session.download_item(
                _file_item("TOPIC 10.pdf"),
                tmp_path,
                dry_run=False,
                index=downloader.build_index(tmp_path),
            )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))
    status, _ = session.download_item(
        _file_item("TOPIC 10.pdf"),
        tmp_path,
        dry_run=False,
        index=downloader.build_index(tmp_path),
    )
    assert status == "downloaded"
    assert target.read_bytes() == new_body
    assert page.expect_calls == 2
    assert not list(tmp_path.rglob("*.part"))


def test_download_keeps_local_modification_when_remote_unchanged(tmp_path: Path) -> None:
    """本地批注/修改过的文件，在远端未更新时不能被覆盖。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\noriginal lecture\n"
    head = _head_response(len(body))
    head.headers["etag"] = '"v1"'
    get = _FakeAPIResponse(headers={"etag": '"v1"'})
    first_session = DownloadSession(
        _FakePage(download=_FakeDownload(body)), _FakeRequestContext(head=head, get=get)
    )
    first_status, _ = first_session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    assert first_status == "downloaded"
    target = tmp_path / "lectures" / "Topic1.pdf"
    modified = b"%PDF-1.7\nmy annotations\n"
    target.write_bytes(modified)

    request = _FakeRequestContext(head=head, get=get)
    page = _FakePage(download=_FakeDownload(b"should-not-be-used"))
    status, name = DownloadSession(page, request).download_item(
        _file_item("Topic1.pdf"), tmp_path, dry_run=False
    )

    assert (status, name) == ("exists", "Topic1.pdf")
    assert target.read_bytes() == modified
    assert page.expect_calls == 0


def test_download_keeps_both_when_local_modified_and_remote_updated(tmp_path: Path) -> None:
    """本地改过且远端也更新时，两份都保留并提示。"""
    from bb_sync.blackboard.downloader import DownloadSession

    old_body = b"%PDF-1.7\noriginal\n"
    new_body = b"%PDF-1.7\nnew remote version\n"
    old_head = _head_response(len(old_body))
    old_head.headers["etag"] = '"v1"'
    first_session = DownloadSession(
        _FakePage(download=_FakeDownload(old_body)),
        _FakeRequestContext(head=old_head, get=_FakeAPIResponse(headers={"etag": '"v1"'})),
    )
    first_session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    target = tmp_path / "lectures" / "Topic1.pdf"
    modified = b"%PDF-1.7\nmy notes\n"
    target.write_bytes(modified)

    new_head = _head_response(len(new_body))
    new_head.headers["etag"] = '"v2"'
    request = _FakeRequestContext(head=new_head, get=_FakeAPIResponse(headers={"etag": '"v2"'}))
    page = _FakePage(download=_FakeDownload(new_body))
    session = DownloadSession(page, request)
    status, name = session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)

    assert status == "downloaded"
    assert name != "Topic1.pdf"
    assert target.read_bytes() == modified
    assert (tmp_path / "lectures" / name).read_bytes() == new_body

    request.calls.clear()
    page2 = _FakePage(download=_FakeDownload(b"unused"))
    status2, name2 = DownloadSession(page2, request).download_item(
        _file_item("Topic1.pdf"), tmp_path, dry_run=False
    )
    assert (status2, name2) == ("exists", f"lectures/{name}")
    assert page2.expect_calls == 0
    assert target.read_bytes() == modified


def test_download_same_name_different_urls_coexist(tmp_path: Path) -> None:
    """不同 URL 的同名附件内容不同时，各自使用稳定文件名并正常增量同步。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    body_a = b"%PDF-1.7\nslides A\n"
    body_b = b"%PDF-1.7\nslides B\n"
    head = _head_response(len(body_a))
    head.headers["etag"] = '"v1"'
    get = _FakeAPIResponse(headers={"etag": '"v1"'})
    request = _FakeRequestContext(head=head, get=get)
    index = build_index(tmp_path)
    item_a = _file_item("Slides.pdf", url="https://bb.cuhk.edu.cn/bbcswebdav/a")
    item_b = _file_item("Slides.pdf", url="https://bb.cuhk.edu.cn/bbcswebdav/b")

    status_a, name_a = DownloadSession(
        _FakePage(download=_FakeDownload(body_a)), request
    ).download_item(item_a, tmp_path, dry_run=False, index=index)
    status_b, name_b = DownloadSession(
        _FakePage(download=_FakeDownload(body_b)), request
    ).download_item(item_b, tmp_path, dry_run=False, index=index)

    assert (status_a, name_a) == ("downloaded", "Slides.pdf")
    assert status_b == "downloaded"
    assert name_b != name_a
    assert (tmp_path / "lectures" / name_a).read_bytes() == body_a
    assert (tmp_path / "lectures" / name_b).read_bytes() == body_b

    request.calls.clear()
    page_a = _FakePage(download=_FakeDownload(b"unused"))
    page_b = _FakePage(download=_FakeDownload(b"unused"))
    status_a2, name_a2 = DownloadSession(page_a, request).download_item(
        item_a, tmp_path, dry_run=False, index=index
    )
    status_b2, name_b2 = DownloadSession(page_b, request).download_item(
        item_b, tmp_path, dry_run=False, index=index
    )
    assert (status_a2, name_a2) == ("exists", "Slides.pdf")
    assert (status_b2, name_b2) == ("exists", f"lectures/{name_b}")
    assert page_a.expect_calls == 0
    assert page_b.expect_calls == 0


def test_download_rejects_incomplete_206(tmp_path: Path) -> None:
    """整块 GET 返回不完整的 206 时，不能覆盖已有文件。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nold\n"
    target = tmp_path / "lectures" / "doc.pdf"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(
        head=_head_response(None),
        get=_FakeAPIResponse(
            status=206,
            headers={"content-range": "bytes 0-4/10", "content-type": "application/pdf"},
            body=b"hello",
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("doc.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


def test_download_accepts_complete_206(tmp_path: Path) -> None:
    """覆盖整个文件的 206 响应可以正常落盘。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nfull\n"
    request = _FakeRequestContext(
        head=_head_response(None),
        get=_FakeAPIResponse(
            status=206,
            headers={"content-range": f"bytes 0-{len(body) - 1}/{len(body)}"},
            body=body,
        ),
    )
    page = _FakePage(error=RuntimeError("浏览器下载不可用"))
    status, name = DownloadSession(page, request).download_item(
        _file_item("doc.pdf"), tmp_path, dry_run=False
    )

    assert (status, name) == ("downloaded", "doc.pdf")
    assert (tmp_path / "lectures" / "doc.pdf").read_bytes() == body


def test_download_prefers_get_validators_over_head(tmp_path: Path) -> None:
    """HEAD 与 GET 版本标识不一致时，记录 GET 侧的标识，避免误写已验证缓存。"""
    from bb_sync.blackboard.downloader import DownloadSession, _read_version, _version_path

    old_body = b"%PDF-1.7\nold version\n"
    new_body = b"%PDF-1.7\nnew version\n"
    head = _head_response(len(old_body))
    head.headers["etag"] = '"v2"'
    item = _file_item("Topic1.pdf")
    request = _FakeRequestContext(
        head=head,
        get=_FakeAPIResponse(
            status=200,
            headers={"etag": '"v1"', "content-type": "application/pdf"},
            body=old_body,
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)
    status, _ = session.download_item(item, tmp_path, dry_run=False)
    assert status == "downloaded"
    record = _read_version(_version_path(tmp_path, item.url))
    assert record is not None
    assert record["etag"] == '"v1"'

    request = _FakeRequestContext(
        head=head,
        get=_FakeAPIResponse(
            status=200,
            headers={"etag": '"v2"', "content-type": "application/pdf"},
            body=new_body,
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)
    status, _ = session.download_item(item, tmp_path, dry_run=False)
    assert status == "downloaded"
    assert (tmp_path / "lectures" / "Topic1.pdf").read_bytes() == new_body


def test_download_browser_path_confirms_get_validators(tmp_path: Path) -> None:
    """浏览器下载通道通过 GET 侧确认版本标识，不把 HEAD 的新标识写进缓存。"""
    from bb_sync.blackboard.downloader import DownloadSession, _read_version, _version_path

    body = b"%PDF-1.7\nold content\n"
    head = _head_response(len(body))
    head.headers["etag"] = '"v2"'
    request = _FakeRequestContext(head=head, get=_FakeAPIResponse(headers={"etag": '"v1"'}))
    item = _file_item("Topic1.pdf")
    session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)
    status, _ = session.download_item(item, tmp_path, dry_run=False)
    assert status == "downloaded"
    record = _read_version(_version_path(tmp_path, item.url))
    assert record is not None
    assert record["etag"] == '"v1"'


def test_download_verifies_content_when_validators_missing(tmp_path: Path) -> None:
    """服务器没给版本标识时，通过下载内容比对确认未变化，不重写本地文件。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nsame body\n"
    head = _head_response(len(body))
    request = _FakeRequestContext(head=head)
    first_session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)
    first_status, _ = first_session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    assert first_status == "downloaded"
    target = tmp_path / "lectures" / "Topic1.pdf"

    page = _FakePage(download=_FakeDownload(body))
    status, name = DownloadSession(page, request).download_item(
        _file_item("Topic1.pdf"), tmp_path, dry_run=False
    )

    assert (status, name) == ("exists", "Topic1.pdf")
    assert target.read_bytes() == body
    assert page.expect_calls == 1


def test_download_uses_browser_channel_and_atomic_write(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7" + b"y" * 5000
    request = _FakeRequestContext(head=_head_response(len(body)))
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Lecture 1.pdf"), tmp_path, dry_run=False)

    assert (status, name) == ("downloaded", "Lecture 1.pdf")
    target = tmp_path / "lectures" / "Lecture 1.pdf"
    assert target.read_bytes() == body
    assert not list(tmp_path.rglob("*.part"))
    assert page.evaluated == ["https://bb.cuhk.edu.cn/bbcswebdav/f"]


def test_download_falls_back_to_buffered_when_browser_fails(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 buffered"
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    page = _FakePage(error=RuntimeError("浏览器下载不可用"))
    session = DownloadSession(page, request)

    status, _ = session.download_item(_file_item("doc.pdf"), tmp_path, dry_run=False)

    assert status == "downloaded"
    assert (tmp_path / "lectures" / "doc.pdf").read_bytes() == body


def test_download_stops_trying_browser_after_first_failure(tmp_path: Path) -> None:
    """浏览器通道首次失败即熔断，本轮后续文件不再重复等超时。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 data"
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    page = _FakePage(error=RuntimeError("浏览器下载不可用"))
    session = DownloadSession(page, request)

    session.download_item(_file_item("a.pdf"), tmp_path, dry_run=False)
    session.download_item(_file_item("b.pdf"), tmp_path, dry_run=False)

    assert session.browser_download_failed is True
    assert page.expect_calls == 1  # 只尝试过一次浏览器下载


def test_download_dry_run_does_not_fetch_body(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    request = _FakeRequestContext(head=_head_response(1234))
    page = _FakePage(download=_FakeDownload(b"unused"))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("new.pdf"), tmp_path, dry_run=True)

    assert (status, name) == ("would-download", "new.pdf")
    assert not (tmp_path / "lectures" / "new.pdf").exists()
    assert page.expect_calls == 0


def test_download_sniffs_extension_via_range_peek(tmp_path: Path) -> None:
    """标题没有扩展名时，补一次 Range 读取来嗅探真实类型。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7" + b"z" * 100
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Lec 01"), tmp_path, dry_run=False)

    assert (status, name) == ("downloaded", "Lec 01.pdf")
    assert (tmp_path / "lectures" / "Lec 01.pdf").exists()
    range_calls = [call for call in request.calls if call[0] == "get"]
    assert range_calls and range_calls[0][1] == {"Range": "bytes=0-4095"}


def test_download_extensionless_existing_still_probes(tmp_path: Path) -> None:
    """无扩展名条目仍需 HEAD + Range 嗅探，之后才能匹配本地已有文件。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7" + b"z" * 100
    lectures = tmp_path / "lectures"
    lectures.mkdir()
    (lectures / "Lec 01.pdf").write_bytes(body)
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)

    status, name = session.download_item(_file_item("Lec 01"), tmp_path, dry_run=False)

    assert (status, name) == ("exists", "Lec 01.pdf")
    assert [call[0] for call in request.calls] == ["fetch", "get"]


def test_download_uses_resolved_filename_for_hw_folder(tmp_path: Path) -> None:
    """页面显示名不含编号时，按 Content-Disposition 解析出的真实文件名归入 hwN。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 data"
    request = _FakeRequestContext(
        head=_head_response(len(body), disposition='attachment; filename="HW2.pdf"')
    )
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(
        _file_item("Download", category="assignments"), tmp_path, dry_run=False
    )

    assert (status, name) == ("downloaded", "HW2.pdf")
    assert (tmp_path / "assignments" / "hw2" / "HW2.pdf").read_bytes() == body


def test_download_rejects_incomplete_file(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    request = _FakeRequestContext(head=_head_response(1000))
    page = _FakePage(download=_FakeDownload(b"short"))
    session = DownloadSession(page, request)

    with pytest.raises(NetworkError):
        session.download_item(_file_item("doc.pdf"), tmp_path, dry_run=False)

    assert not (tmp_path / "lectures" / "doc.pdf").exists()
    assert not (tmp_path / "lectures" / "doc.pdf.part").exists()


def test_download_updates_index_for_same_run(tmp_path: Path) -> None:
    """同一轮里新落盘的文件要写入索引，供后续不同名同内容的大文件去重。"""
    from bb_sync.blackboard.downloader import SIZE_DEDUP_THRESHOLD, DownloadSession

    size = SIZE_DEDUP_THRESHOLD + 100
    body = b"q" * size
    request = _FakeRequestContext(head=_head_response(size))
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)
    index: dict = {}

    status1, _ = session.download_item(_file_item("a.pdf"), tmp_path, dry_run=False, index=index)
    status2, name2 = session.download_item(
        _file_item("b.pdf"), tmp_path, dry_run=False, index=index
    )

    assert status1 == "downloaded"
    assert (status2, name2) == ("exists", "lectures/a.pdf")


def test_download_does_not_skip_distinct_same_size_files(tmp_path: Path) -> None:
    """不同链接的文件即使大小和后缀相同，也必须分别核对内容。"""
    from bb_sync.blackboard.downloader import SIZE_DEDUP_THRESHOLD, DownloadSession

    size = SIZE_DEDUP_THRESHOLD + 100
    first_body = b"q" * size
    second_body = b"r" * size
    request = _FakeRequestContext(head=_head_response(size))
    first_session = DownloadSession(_FakePage(download=_FakeDownload(first_body)), request)
    second_session = DownloadSession(_FakePage(download=_FakeDownload(second_body)), request)
    index: dict = {}
    second_item = _file_item("b.pdf")
    second_item.url = "https://bb.cuhk.edu.cn/bbcswebdav/another-file"

    first_status, _ = first_session.download_item(
        _file_item("a.pdf"), tmp_path, dry_run=False, index=index
    )
    second_status, _ = second_session.download_item(
        second_item, tmp_path, dry_run=False, index=index
    )

    assert first_status == "downloaded"
    assert second_status == "downloaded"
    assert (tmp_path / "lectures" / "a.pdf").read_bytes() == first_body
    assert (tmp_path / "lectures" / "b.pdf").read_bytes() == second_body


# ---------------------------------------------------------------- 下载器断线透传


def test_downloader_propagates_target_closed_at_all_boundaries() -> None:
    from bb_sync.blackboard.downloader import DownloadSession
    from bb_sync.blackboard.models import FileItem

    item = FileItem("Tutorial 1", "https://bb/x", "tutorials")

    class _BoomRequest:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def fetch(self, *args, **kwargs):
            raise self.exc

        def get(self, *args, **kwargs):
            raise self.exc

    error = _fake_target_closed()
    session = DownloadSession(object(), _BoomRequest(error))
    with pytest.raises(Exception) as got:
        session.probe(item)
    assert got.value is error
    with pytest.raises(Exception) as got_head:
        session._peek_head(item.url)
    assert got_head.value is error
    with pytest.raises(Exception) as got_buffered:
        session._try_buffered(item.url, Path("unused.part"))
    assert got_buffered.value is error

    class _BoomPage:
        def expect_download(self, **kwargs):
            raise error

    session2 = DownloadSession(_BoomPage(), _BoomRequest(error))
    part = Path("unused2.part")
    with pytest.raises(Exception) as got_browser:
        session2._try_browser_download(item.url, part)
    assert got_browser.value is error
    assert not part.exists()

    # 普通局部异常继续按原有降级逻辑处理。
    ordinary = DownloadSession(object(), _BoomRequest(RuntimeError("network")))
    name, size = ordinary.probe(item)
    assert name == "Tutorial 1" and size is None
    assert ordinary._peek_head(item.url) == b""
    assert ordinary._try_buffered(item.url, Path("unused3.part")) is False


# ---------------------------------------------------------------- 超时、停滞恢复、资源释放与进度显示


class _FakeArtifact:
    def __init__(self, absolute_path: Path) -> None:
        self.absolute_path = str(absolute_path)


class _AsyncFakeDownloadImpl:
    """模拟 Playwright 内部异步 Download 实现（含 _artifact / failure / save_as / cancel / delete）。"""

    def __init__(
        self,
        *,
        artifact_path: Path,
        body: bytes = b"",
        hang_forever: bool = False,
        save_hang: bool = False,
        failure_error: Exception | None = None,
        save_error: Exception | None = None,
        cancel_error: Exception | None = None,
        delete_error: Exception | None = None,
        write_chunks: list[tuple[float, bytes]] | None = None,
        trickle_forever: bool = False,
    ) -> None:
        self._artifact = _FakeArtifact(artifact_path)
        self._artifact_path = artifact_path
        self._body = body
        self._hang_forever = hang_forever
        self._save_hang = save_hang
        self._failure_error = failure_error
        self._save_error = save_error
        self._cancel_error = cancel_error
        self._delete_error = delete_error
        self._write_chunks = write_chunks or []
        self._trickle_forever = trickle_forever
        self.canceled = False
        self.deleted = False
        self._done_event: asyncio.Event | None = None
        self._failure_reason: str | None = None

    async def failure(self) -> str | None:
        if self._failure_error is not None:
            raise self._failure_error
        self._done_event = asyncio.Event()
        if self._hang_forever:
            await self._done_event.wait()
            return self._failure_reason
        if self._trickle_forever:
            cr = self._artifact_path.with_name(f"{self._artifact_path.name}.crdownload")
            cr.parent.mkdir(parents=True, exist_ok=True)
            with cr.open("ab") as fh:
                while not self._done_event.is_set():
                    fh.write(b"x")
                    fh.flush()
                    await asyncio.sleep(0.015)
            return self._failure_reason
        if self._write_chunks:
            cr = self._artifact_path.with_name(f"{self._artifact_path.name}.crdownload")
            cr.parent.mkdir(parents=True, exist_ok=True)
            with cr.open("wb") as fh:
                for delay, chunk in self._write_chunks:
                    await asyncio.sleep(delay)
                    if self._done_event.is_set():
                        return self._failure_reason
                    fh.write(chunk)
                    fh.flush()
            self._body = cr.read_bytes()
            return None
        return None

    async def save_as(self, path: str) -> None:
        if self._save_error is not None:
            raise self._save_error
        if self._save_hang:
            await asyncio.sleep(10.0)
        Path(path).write_bytes(self._body)

    async def cancel(self) -> None:
        self.canceled = True
        if self._cancel_error is not None:
            raise self._cancel_error
        self._failure_reason = "canceled"
        if self._done_event is not None:
            self._done_event.set()

    async def delete(self) -> None:
        self.deleted = True
        if self._delete_error is not None:
            raise self._delete_error
        for candidate in (
            self._artifact_path,
            self._artifact_path.with_name(f"{self._artifact_path.name}.crdownload"),
        ):
            candidate.unlink(missing_ok=True)


class _AsyncFakeDownload:
    """模拟 Playwright 同步包装器 Download：通过独立事件循环执行内部协程。"""

    def __init__(self, impl: _AsyncFakeDownloadImpl, *, url: str = "") -> None:
        self._impl_obj = impl
        self.url = url

    def _sync(self, coro: Any) -> Any:
        return asyncio.run(coro)


class _QueuedPage:
    """每次 expect_download 依次弹出一个预置 Download 或异常。"""

    def __init__(self, downloads: list[Any]) -> None:
        self._downloads = list(downloads)
        self.expect_calls = 0

    def expect_download(self, timeout=None):
        self.expect_calls += 1
        nxt = self._downloads.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return _ExpectDownload(nxt)

    def evaluate(self, script: str, arg: str | None = None):
        return None


class _DisposableAPIResponse(_FakeAPIResponse):
    """记录 dispose() 调用次数的 APIResponse 替身。"""

    def __init__(
        self,
        *,
        body: bytes = b"",
        headers: dict | None = None,
        status: int = 200,
        body_error: Exception | None = None,
        dispose_error: Exception | None = None,
    ) -> None:
        super().__init__(body=body, headers=headers, status=status)
        self._body_error = body_error
        self._dispose_error = dispose_error
        self.disposed = 0

    def body(self) -> bytes:
        if self._body_error is not None:
            raise self._body_error
        return self._body

    def dispose(self) -> None:
        self.disposed += 1
        if self._dispose_error is not None:
            raise self._dispose_error


class _RecordingRequestContext(_FakeRequestContext):
    """记录传入 timeout 与响应对象的请求上下文替身。"""

    def __init__(self, *, head=None, get=None) -> None:
        super().__init__(head=head, get=get)
        self.timeouts: list[tuple[str, int | None]] = []

    def fetch(self, url: str, method: str = "GET", timeout=None, **kwargs):
        self.timeouts.append(("fetch", timeout))
        return super().fetch(url, method=method, timeout=timeout, **kwargs)

    def get(self, url: str, timeout=None, headers=None, **kwargs):
        self.timeouts.append(("get", timeout))
        return super().get(url, timeout=timeout, headers=headers, **kwargs)


def test_browser_download_stall_timeout_cancels_and_falls_back(tmp_path: Path) -> None:
    """浏览器下载无进度卡死时必须触发停滞超时、取消 Chrome 下载并回退兜底通道。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nrecovered via buffered\n"
    artifact = tmp_path / "artifacts" / "guid-stall"
    impl = _AsyncFakeDownloadImpl(artifact_path=artifact, hang_forever=True)
    page = _FakePage(download=_AsyncFakeDownload(impl))
    get_resp = _DisposableAPIResponse(body=body, headers={"content-type": "application/pdf"})
    head_resp = _DisposableAPIResponse(headers={"content-length": str(len(body))})
    request = _RecordingRequestContext(head=head_resp, get=get_resp)

    session = DownloadSession(
        page,
        request,
        stall_timeout_ms=100,
        max_timeout_ms=1000,
        control_timeout_ms=500,
        poll_interval_s=0.02,
    )
    status, name = session.download_item(_file_item("Lecture 5_LLMs.pdf"), tmp_path, dry_run=False)

    assert (status, name) == ("downloaded", "Lecture 5_LLMs.pdf")
    assert impl.canceled is True
    assert impl.deleted is True
    assert get_resp.disposed == 1
    assert head_resp.disposed == 1
    assert (tmp_path / "lectures" / "Lecture 5_LLMs.pdf").read_bytes() == body
    assert not list(tmp_path.rglob("*.part"))


def test_browser_download_progress_prevents_false_stall_timeout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """大文件持续增长时即便总耗时超过停滞阈值也不误超时，并在非 TTY 下输出低噪音进度。"""
    from bb_sync.blackboard.downloader import DownloadSession
    from bb_sync.core.output import Console

    chunks = [(0.035, b"%PDF-1.7\n" + b"a" * 2048)] + [(0.035, b"b" * 2048) for _ in range(5)]
    total_size = sum(len(chunk) for _, chunk in chunks)
    artifact = tmp_path / "artifacts" / "guid-large"
    impl = _AsyncFakeDownloadImpl(artifact_path=artifact, write_chunks=chunks)
    page = _FakePage(download=_AsyncFakeDownload(impl))
    request = _RecordingRequestContext(
        head=_DisposableAPIResponse(headers={"content-length": str(total_size)})
    )
    console = Console()
    session = DownloadSession(
        page,
        request,
        console,
        stall_timeout_ms=100,
        max_timeout_ms=2000,
        poll_interval_s=0.02,
        progress_delay_s=0.05,
        progress_interval_s=0.08,
    )

    status, name = session.download_item(_file_item("Lecture 5_LLMs.pdf"), tmp_path, dry_run=False)
    captured = capsys.readouterr()

    assert (status, name) == ("downloaded", "Lecture 5_LLMs.pdf")
    assert impl.canceled is False
    assert impl.deleted is True
    assert captured.out == ""
    assert "正在下载 Lecture 5_LLMs.pdf" in captured.err


def test_browser_download_max_timeout_aborts_trickle(tmp_path: Path) -> None:
    """极低速持续滴流超过总超时上限时也必须中止并抛明确超时错误。"""
    from bb_sync.blackboard.downloader import DownloadSession

    artifact = tmp_path / "artifacts" / "guid-trickle"
    impl = _AsyncFakeDownloadImpl(artifact_path=artifact, trickle_forever=True)
    page = _FakePage(download=_AsyncFakeDownload(impl))
    request = _RecordingRequestContext(
        head=_DisposableAPIResponse(headers={"content-length": "999999"}),
        get=RuntimeError("buffered unavailable"),
    )
    session = DownloadSession(
        page,
        request,
        stall_timeout_ms=500,
        max_timeout_ms=120,
        control_timeout_ms=500,
        poll_interval_s=0.02,
    )

    with pytest.raises(NetworkError, match="浏览器下载超时"):
        session.download_item(_file_item("Huge.pdf"), tmp_path, dry_run=False)

    assert impl.canceled is True
    assert impl.deleted is True
    assert not list(tmp_path.rglob("*.part"))


def test_browser_download_save_as_timeout_recovers(tmp_path: Path) -> None:
    """浏览器下载完成后若 save_as 阻塞，也受 save_timeout_ms 约束并回退兜底。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nfallback after save timeout\n"
    artifact = tmp_path / "artifacts" / "guid-save-hang"
    impl = _AsyncFakeDownloadImpl(artifact_path=artifact, body=body, save_hang=True)
    page = _FakePage(download=_AsyncFakeDownload(impl))
    request = _RecordingRequestContext(
        head=_DisposableAPIResponse(headers={"content-length": str(len(body))}),
        get=_DisposableAPIResponse(body=body),
    )
    session = DownloadSession(
        page,
        request,
        save_timeout_ms=80,
        control_timeout_ms=500,
        poll_interval_s=0.02,
    )

    status, _ = session.download_item(_file_item("Slide.pdf"), tmp_path, dry_run=False)

    assert status == "downloaded"
    assert impl.deleted is True
    assert (tmp_path / "lectures" / "Slide.pdf").read_bytes() == body


def test_sync_course_continues_after_single_file_download_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """单文件超时失败只记失败告警，不能阻断同门课程后续文件的正常同步。"""
    from bb_sync.blackboard import scraper
    from bb_sync.blackboard.downloader import DownloadSession
    from bb_sync.blackboard.models import Course, FileItem, SyncStats
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console
    from bb_sync.core.service import SyncOptions, sync_course

    item_stuck = FileItem(
        name="Lecture 5_LLMs.pdf",
        url="https://bb.cuhk.edu.cn/bbcswebdav/stuck",
        category="lectures",
    )
    item_ok = FileItem(
        name="Lecture 6_Agents.pdf",
        url="https://bb.cuhk.edu.cn/bbcswebdav/ok",
        category="lectures",
    )
    ok_body = b"%PDF-1.7\nlecture 6 ok\n"

    monkeypatch.setattr(scraper, "collect_menu_links", lambda page, course: [("u", "Content")])
    monkeypatch.setattr(
        scraper,
        "find_files",
        lambda *args, **kwargs: [item_stuck, item_ok],
    )

    class _PerUrlRequest:
        def fetch(self, url: str, method: str = "GET", timeout=None, **kwargs):
            if url == item_ok.url:
                return _DisposableAPIResponse(headers={"content-length": str(len(ok_body))})
            return _DisposableAPIResponse(headers={"content-length": "99999"})

        def get(self, url: str, timeout=None, headers=None, **kwargs):
            if url == item_ok.url:
                return _DisposableAPIResponse(body=ok_body)
            raise RuntimeError("Request timed out")

    stuck_impl = _AsyncFakeDownloadImpl(
        artifact_path=tmp_path / "artifacts" / "stuck",
        hang_forever=True,
    )
    page = _QueuedPage([_AsyncFakeDownload(stuck_impl), _FakeDownload(ok_body)])
    console = Console()
    downloads = DownloadSession(
        page,
        _PerUrlRequest(),
        console,
        stall_timeout_ms=80,
        max_timeout_ms=500,
        control_timeout_ms=300,
        poll_interval_s=0.02,
    )
    course = Course(bb_id="_1_1", title="MDS5110:NLP")
    options = SyncOptions(
        settings=Settings(),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=console,
    )
    stats = SyncStats()

    sync_course(page, course, tmp_path / "MDS5110", options, stats, downloads)
    captured = capsys.readouterr()

    assert stats.failed == 1
    assert stats.downloaded == 1
    assert (tmp_path / "MDS5110" / "lectures" / "Lecture 6_Agents.pdf").read_bytes() == ok_body
    assert "下载失败" in captured.err
    assert "超时" in captured.err
    assert captured.out == ""


def test_async_download_and_dispose_propagate_target_closed(tmp_path: Path) -> None:
    """异步下载等待、落盘、取消/清理以及 APIResponse.dispose 遇到断线必须透传。"""
    from bb_sync.blackboard.downloader import DownloadSession

    error = _fake_target_closed()

    # 1) failure() 阶段断线
    impl_fail = _AsyncFakeDownloadImpl(
        artifact_path=tmp_path / "a1",
        failure_error=error,
    )
    session = DownloadSession(
        _FakePage(download=_AsyncFakeDownload(impl_fail)),
        _RecordingRequestContext(head=_DisposableAPIResponse()),
        poll_interval_s=0.01,
    )
    with pytest.raises(Exception) as got_fail:
        session._try_browser_download("https://bb/x", tmp_path / "p1.part")
    assert got_fail.value is error
    assert impl_fail.deleted is False

    # 2) save_as() 阶段断线
    impl_save = _AsyncFakeDownloadImpl(
        artifact_path=tmp_path / "a2",
        save_error=error,
    )
    session2 = DownloadSession(
        _FakePage(download=_AsyncFakeDownload(impl_save)),
        _RecordingRequestContext(head=_DisposableAPIResponse()),
        poll_interval_s=0.01,
    )
    with pytest.raises(Exception) as got_save:
        session2._try_browser_download("https://bb/x", tmp_path / "p2.part")
    assert got_save.value is error
    assert impl_save.deleted is False

    # 3) APIResponse.dispose() 阶段断线
    head_bad = _DisposableAPIResponse(headers={"content-length": "10"}, dispose_error=error)
    session3 = DownloadSession(object(), _RecordingRequestContext(head=head_bad))
    with pytest.raises(Exception) as got_dispose:
        session3.probe(_file_item("Doc.pdf"))
    assert got_dispose.value is error


def test_api_response_disposed_in_all_request_paths(tmp_path: Path) -> None:
    """HEAD 探测、Range 嗅探、Range 版本确认与兜底 GET 无论成功失败都必须 dispose。"""
    from bb_sync.blackboard.downloader import DownloadSession

    head_resp = _DisposableAPIResponse(headers={"etag": '"v1"', "content-length": "16"})
    get_resp = _DisposableAPIResponse(
        body=b"%PDF-1.7\ncontent",
        headers={"etag": '"v1"', "content-type": "application/pdf"},
    )
    request = _RecordingRequestContext(head=head_resp, get=get_resp)
    session = DownloadSession(_FakePage(download=_FakeDownload(b"%PDF-1.7\ncontent")), request)
    status, _ = session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    assert status == "downloaded"
    assert head_resp.disposed == 1
    assert get_resp.disposed == 1  # _confirm_get_headers

    # _peek_head 与 _try_buffered 即使 body() 抛异常也要 dispose
    peek_resp = _DisposableAPIResponse(body_error=RuntimeError("read broken"))
    buffered_resp = _DisposableAPIResponse(body_error=RuntimeError("read broken"))
    s_peek = DownloadSession(object(), _RecordingRequestContext(get=peek_resp))
    assert s_peek._peek_head("https://bb/a") == b""
    assert peek_resp.disposed == 1

    s_buf = DownloadSession(object(), _RecordingRequestContext(get=buffered_resp))
    assert s_buf._try_buffered("https://bb/a", tmp_path / "x.part") is False
    assert buffered_resp.disposed == 1


def test_browser_validators_skip_range_get_when_accept_ranges_none(tmp_path: Path) -> None:
    """HEAD 已声明 Accept-Ranges: none 时跳过确认 GET，避免把大文件再整包拉一遍。"""
    from bb_sync.blackboard.downloader import DownloadSession, _read_version, _version_path

    body = b"%PDF-1.7\nno range server\n"
    head = _DisposableAPIResponse(
        headers={
            "content-length": str(len(body)),
            "etag": '"v-head"',
            "accept-ranges": "none",
        }
    )
    request = _RecordingRequestContext(head=head, get=RuntimeError("should not call GET"))
    item = _file_item("BigDeck.pdf")
    session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)

    status, _ = session.download_item(item, tmp_path, dry_run=False)

    assert status == "downloaded"
    assert [call[0] for call in request.calls] == ["fetch"]
    record = _read_version(_version_path(tmp_path, item.url))
    assert record is not None and record["etag"] == '"v-head"'


def test_buffered_timeout_scales_with_file_size(tmp_path: Path) -> None:
    """兜底整块读取超时按已知文件大小动态放宽，避免大 PDF 误超时且有上限保护。"""
    from bb_sync.blackboard.downloader import (
        BUFFERED_TIMEOUT_MS,
        DOWNLOAD_MAX_TIMEOUT_MS,
        DownloadSession,
        _buffered_timeout_ms,
    )

    assert _buffered_timeout_ms(None) == BUFFERED_TIMEOUT_MS
    assert _buffered_timeout_ms(1024 * 1024) == BUFFERED_TIMEOUT_MS
    mid = _buffered_timeout_ms(50 * 1024 * 1024)
    assert BUFFERED_TIMEOUT_MS < mid < DOWNLOAD_MAX_TIMEOUT_MS
    assert _buffered_timeout_ms(500 * 1024 * 1024) == DOWNLOAD_MAX_TIMEOUT_MS

    body = b"%PDF-1.7\nok"
    request = _RecordingRequestContext(
        head=_DisposableAPIResponse(headers={"content-length": str(len(body))}),
        get=_DisposableAPIResponse(body=body),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("no browser")), request)
    assert session._try_buffered(
        "https://bb/huge.pdf",
        tmp_path / "huge.part",
        expected_size=50 * 1024 * 1024,
    )
    assert request.timeouts == [("get", mid)]


def test_browser_circuit_breaker_tolerates_single_transient_stall_after_success(
    tmp_path: Path,
) -> None:
    """浏览器通道曾成功后，单次传输停滞仅回退当前文件；连续两次失败才熔断。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\ndata\n"
    stall1 = _AsyncFakeDownloadImpl(artifact_path=tmp_path / "a1", hang_forever=True)
    stall2 = _AsyncFakeDownloadImpl(artifact_path=tmp_path / "a2", hang_forever=True)
    stall3 = _AsyncFakeDownloadImpl(artifact_path=tmp_path / "a3", hang_forever=True)
    page = _QueuedPage(
        [
            _FakeDownload(body),
            _AsyncFakeDownload(stall1),
            _FakeDownload(body),
            _AsyncFakeDownload(stall2),
            _AsyncFakeDownload(stall3),
        ]
    )
    request = _RecordingRequestContext(
        head=_DisposableAPIResponse(headers={"content-length": str(len(body))}),
        get=_DisposableAPIResponse(body=body),
    )
    session = DownloadSession(
        page,
        request,
        stall_timeout_ms=60,
        max_timeout_ms=500,
        control_timeout_ms=300,
        poll_interval_s=0.015,
    )

    # 第 1 个成功 -> 标记通道可用
    assert (
        session.download_item(_file_item("f1.pdf", url="https://bb/1"), tmp_path, False)[0]
        == "downloaded"
    )
    assert session.browser_download_failed is False

    # 第 2 个传输停滞 -> 回退兜底但未永久熔断
    assert (
        session.download_item(_file_item("f2.pdf", url="https://bb/2"), tmp_path, False)[0]
        == "downloaded"
    )
    assert session.browser_download_failed is False

    # 第 3 个恢复走浏览器流式成功 -> 连续失败计数归零
    assert (
        session.download_item(_file_item("f3.pdf", url="https://bb/3"), tmp_path, False)[0]
        == "downloaded"
    )
    assert session.browser_download_failed is False

    # 第 4、5 个连续两次传输停滞 -> 触发熔断，第 6 个直接走兜底不再尝试浏览器
    assert (
        session.download_item(_file_item("f4.pdf", url="https://bb/4"), tmp_path, False)[0]
        == "downloaded"
    )
    assert session.browser_download_failed is False
    assert (
        session.download_item(_file_item("f5.pdf", url="https://bb/5"), tmp_path, False)[0]
        == "downloaded"
    )
    assert session.browser_download_failed is True
    calls_before = page.expect_calls
    assert (
        session.download_item(_file_item("f6.pdf", url="https://bb/6"), tmp_path, False)[0]
        == "downloaded"
    )
    assert page.expect_calls == calls_before


def test_download_progress_tty_vs_non_tty_quiet_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """实时进度条仅在 stderr 交互式 TTY 且非 --quiet/--json 时激活，绝不污染 stdout 或误解析方括号。"""
    from rich.console import Console as RichConsole

    from bb_sync.blackboard.downloader import DownloadSession
    from bb_sync.core.output import Console

    # 1) 交互式 TTY stderr：就地渲染并保留字面方括号，stdout 保持干净
    monkeypatch.delenv("TERM", raising=False)
    err_buf = io.StringIO()
    fake_tty = RichConsole(
        file=err_buf,
        force_terminal=True,
        force_interactive=True,
        legacy_windows=False,
        color_system="standard",
        width=100,
        highlight=False,
    )
    tty_console = Console()
    monkeypatch.setattr(Console, "_err", property(lambda self: fake_tty))
    assert tty_console.is_err_tty is True
    with tty_console.download_progress("[lectures] Lecture [5]_LLMs.pdf", total=10_000) as prog:
        assert prog.active is True
        prog.update(4_000)
    rendered = err_buf.getvalue()
    assert "[lectures] Lecture [5]_LLMs.pdf" in rendered
    assert capsys.readouterr().out == ""

    # 2) --quiet 与 --json 即使在 TTY 上也彻底静默
    for flag_console in (Console(quiet=True), Console(json_mode=True)):
        assert flag_console.is_err_tty is False
        with flag_console.download_progress("[lectures] x.pdf", total=10_000) as prog:
            assert prog.active is False
            prog.update(5_000)
        DownloadSession(object(), object(), flag_console)._log_progress_line(
            "lectures", "x.pdf", received=5_000, total=10_000, elapsed=10.0
        )
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == ""

    # 3) 非 TTY 环境关闭交互式进度条
    monkeypatch.undo()
    plain_console = Console()
    assert plain_console.is_err_tty is False


# ---------------------------------------------------------------- 中断取消与孤儿分片清理


def test_browser_download_keyboard_interrupt_cancels_and_propagates(tmp_path: Path) -> None:
    """下载中途收到 KeyboardInterrupt 时主动取消 Chrome 下载、清理 .part 并原样向上传播。"""
    from bb_sync.blackboard.downloader import DownloadSession
    from bb_sync.core.output import Console

    class _InterruptConsole(Console):
        def line(self, *segments: tuple[str, str]) -> None:
            raise KeyboardInterrupt()

    artifact = tmp_path / "artifacts" / "guid-interrupt"
    impl = _AsyncFakeDownloadImpl(artifact_path=artifact, hang_forever=True)
    page = _FakePage(download=_AsyncFakeDownload(impl))
    request = _RecordingRequestContext(
        head=_DisposableAPIResponse(headers={"content-length": "999999"})
    )
    session = DownloadSession(
        page,
        request,
        _InterruptConsole(),
        stall_timeout_ms=5000,
        max_timeout_ms=10000,
        control_timeout_ms=500,
        poll_interval_s=0.02,
        progress_delay_s=0.03,
    )

    with pytest.raises(KeyboardInterrupt):
        session.download_item(_file_item("Lecture 5_LLMs.pdf"), tmp_path, dry_run=False)

    assert impl.canceled is True
    assert not list(tmp_path.rglob("*.part"))


def test_cleanup_stale_parts_removes_only_stale_bb_sync_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仅清理超过阈值的 .bb-sync-*.part 孤儿分片，保留新鲜分片、非前缀分片与 .git 内文件；dry-run 不删除。"""
    from bb_sync.blackboard import scraper
    from bb_sync.blackboard.downloader import (
        STALE_PART_AGE_S,
        DownloadSession,
        cleanup_stale_parts,
    )
    from bb_sync.blackboard.models import Course, SyncStats
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console
    from bb_sync.core.service import SyncOptions, sync_course

    now = time.time()
    old_mtime = now - (STALE_PART_AGE_S + 120)
    fresh_mtime = now - 30

    lectures = tmp_path / "lectures"
    lectures.mkdir()
    stale_part = lectures / ".bb-sync-old1.part"
    fresh_part = lectures / ".bb-sync-active.part"
    user_part = lectures / "other-tool.part"
    normal_pdf = lectures / ".bb-sync-doc.pdf"
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    git_part = git_dir / ".bb-sync-ignored.part"

    for p, mtime in (
        (stale_part, old_mtime),
        (fresh_part, fresh_mtime),
        (user_part, old_mtime),
        (normal_pdf, old_mtime),
        (git_part, old_mtime),
    ):
        p.write_bytes(b"tmp")
        os.utime(p, (mtime, mtime))

    # dry-run 同步不能清理任何文件
    monkeypatch.setattr(scraper, "collect_menu_links", lambda page, course: [])
    course = Course(bb_id="_1_1", title="MDS5110:NLP")
    dry_opts = SyncOptions(
        settings=Settings(),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
        dry_run=True,
    )
    sync_course(
        object(),
        course,
        tmp_path,
        dry_opts,
        SyncStats(),
        DownloadSession(object(), object()),
    )
    assert stale_part.exists()

    # 真实同步（或直接调用 cleanup_stale_parts）只删除陈旧 .bb-sync-*.part
    removed = cleanup_stale_parts(tmp_path, now=now)
    assert removed == 1
    assert not stale_part.exists()
    assert fresh_part.exists()
    assert user_part.exists()
    assert normal_pdf.exists()
    assert git_part.exists()

    # 再次重建陈旧分片，验证非 dry-run 的 sync_course 自动调用清理
    stale_part.write_bytes(b"tmp")
    os.utime(stale_part, (old_mtime, old_mtime))
    real_opts = SyncOptions(
        settings=Settings(),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
        dry_run=False,
    )
    sync_course(
        object(),
        course,
        tmp_path,
        real_opts,
        SyncStats(),
        DownloadSession(object(), object()),
    )
    assert not stale_part.exists()


def test_download_item_part_unlink_retries_after_gc_on_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows 上删除 .part 首次遇 PermissionError 时应先 gc.collect() 再重试删除，且不掩盖原异常。"""
    from bb_sync.blackboard import downloader
    from bb_sync.blackboard.downloader import DownloadSession

    events: list[str] = []
    real_unlink = Path.unlink
    real_collect = downloader.gc.collect
    failed_once = False

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal failed_once
        if self.name.startswith(".bb-sync-") and self.name.endswith(".part") and not failed_once:
            failed_once = True
            events.append("unlink_perm_error")
            raise PermissionError("file in use")
        if self.name.startswith(".bb-sync-") and self.name.endswith(".part"):
            events.append("unlink_ok")
        real_unlink(self, missing_ok=missing_ok)

    def tracked_collect() -> int:
        events.append("gc_collect")
        return real_collect()

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    monkeypatch.setattr(downloader.gc, "collect", tracked_collect)

    request = _RecordingRequestContext(
        head=_DisposableAPIResponse(headers={"content-length": "100"}),
        get=RuntimeError("network down"),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("no browser")), request)

    with pytest.raises(NetworkError):
        session.download_item(_file_item("Doc.pdf"), tmp_path, dry_run=False)

    assert events[:3] == ["unlink_perm_error", "gc_collect", "unlink_ok"]
    assert not list(tmp_path.rglob("*.part"))


def test_download_sanitizes_encoded_nul_and_reserved_names_and_continues(tmp_path: Path) -> None:
    """畸形响应头文件名（%00、控制字符、Windows 保留名）应被清理且不中断后续文件下载。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 data"
    cases = [
        ("Download", "attachment; filename*=UTF-8''bad%00name.pdf", "bad_name.pdf"),
        ("Download", "attachment; filename*=UTF-8''CON.pdf", "CON_.pdf"),
        ("Download", "attachment; filename*=UTF-8''ctrl%09char%0A.pdf", "ctrl_char_.pdf"),
        ("next.pdf", None, "next.pdf"),
    ]
    for idx, (label, disposition, expected) in enumerate(cases):
        request = _FakeRequestContext(head=_head_response(len(body), disposition=disposition))
        session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)
        item = _file_item(label, url=f"https://bb.cuhk.edu.cn/bbcswebdav/file-{idx}")
        result = session.download_item(item, tmp_path, dry_run=False)
        assert result == ("downloaded", expected)
        assert (tmp_path / "lectures" / expected).read_bytes() == body
