"""下载探测、增量去重、双通道落盘与错误传播。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bb_sync.core.errors import (
    NetworkError,
)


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
            raise OSError("HEAD 不可用")
        return self._head

    def get(self, url: str, timeout=None, headers=None, **kwargs):
        self.calls.append(("get", headers))
        if isinstance(self._get, Exception):
            raise self._get
        if self._get is None:
            raise OSError("GET 不可用")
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


def _file_item(name: str, *, category: str = "lectures"):
    from bb_sync.blackboard.models import FileItem

    return FileItem(name=name, url="https://bb.cuhk.edu.cn/bbcswebdav/f", category=category)


def _head_response(size: int | None, *, disposition: str | None = None) -> _FakeAPIResponse:
    headers: dict[str, str] = {}
    if size is not None:
        headers["content-length"] = str(size)
    if disposition is not None:
        headers["content-disposition"] = disposition
    return _FakeAPIResponse(headers=headers)


def test_download_skips_existing_without_fetching_body(tmp_path: Path) -> None:
    """链接名已有可信扩展名且本地已存在：直接返回 exists，不 HEAD 也不下载体。"""
    from bb_sync.blackboard.downloader import DownloadSession

    lectures = tmp_path / "lectures"
    lectures.mkdir()
    (lectures / "Topic1.pdf").write_bytes(b"x" * 10)
    request = _FakeRequestContext(head=_head_response(10))
    page = _FakePage(download=_FakeDownload(b"should-not-be-used"))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)

    assert (status, name) == ("exists", "Topic1.pdf")
    assert page.expect_calls == 0
    assert page.evaluated == []
    assert request.calls == []  # 快路径完全不需要 HEAD/GET


def test_download_existing_trusted_name_matches_index_without_probe(tmp_path: Path) -> None:
    """本地索引已有同名文件时也不发 HEAD，并保持 exists 显示名。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    target = tmp_path / "assignments" / "hw1" / "HW1.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    index = build_index(tmp_path)
    request = _FakeRequestContext(head=RuntimeError("不应探测"))
    page = _FakePage(download=_FakeDownload(b"unused"))
    session = DownloadSession(page, request)

    status, name = session.download_item(
        _file_item("HW1.pdf"), tmp_path, dry_run=False, index=index
    )

    assert (status, name) == ("exists", "assignments/hw1/HW1.pdf")
    assert request.calls == []


def test_download_trusted_existing_dry_run_skips_probe(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    lectures = tmp_path / "lectures"
    lectures.mkdir()
    (lectures / "Topic1.pdf").write_bytes(b"x")
    request = _FakeRequestContext(head=RuntimeError("不应探测"))
    session = DownloadSession(_FakePage(), request)

    assert session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=True) == (
        "exists",
        "Topic1.pdf",
    )
    assert request.calls == []


def test_download_extensionless_existing_still_probes(tmp_path: Path) -> None:
    """无扩展名条目仍需 HEAD + Range 嗅探，之后才能匹配本地已有文件。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7" + b"z" * 100
    lectures = tmp_path / "lectures"
    lectures.mkdir()
    (lectures / "Lec 01.pdf").write_bytes(body)
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    session = DownloadSession(_FakePage(), request)

    status, name = session.download_item(_file_item("Lec 01"), tmp_path, dry_run=False)

    assert (status, name) == ("exists", "Lec 01.pdf")
    assert [call[0] for call in request.calls] == ["fetch", "get"]


def test_trusted_link_name_rejects_placeholders_and_unknown_suffixes() -> None:
    from bb_sync.blackboard.downloader import _trusted_link_name

    assert _trusted_link_name(_file_item("Lecture 1.pdf")) == "Lecture 1.pdf"
    assert _trusted_link_name(_file_item(" bad/name?.pdf ")) == "bad_name_.pdf"
    for name in (None, "", "Download", "untitled", "LINK", "Lec 01", "raw.bin", "raw.exe"):
        assert _trusted_link_name(_file_item(name)) is None  # type: ignore[arg-type]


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
    from playwright.sync_api import Error as PWError

    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 buffered"
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    page = _FakePage(error=PWError("浏览器下载不可用"))
    session = DownloadSession(page, request)

    status, _ = session.download_item(_file_item("doc.pdf"), tmp_path, dry_run=False)

    assert status == "downloaded"
    assert (tmp_path / "lectures" / "doc.pdf").read_bytes() == body


def test_download_stops_trying_browser_after_first_failure(tmp_path: Path) -> None:
    """浏览器通道首次失败即熔断，本轮后续文件不再重复等超时。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 data"
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    page = _FakePage(error=TimeoutError("浏览器下载不可用"))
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
    from bb_sync.core.errors import NetworkError

    request = _FakeRequestContext(head=_head_response(1000))
    page = _FakePage(download=_FakeDownload(b"short"))
    session = DownloadSession(page, request)

    with pytest.raises(NetworkError):
        session.download_item(_file_item("doc.pdf"), tmp_path, dry_run=False)

    assert not (tmp_path / "lectures" / "doc.pdf").exists()
    assert not (tmp_path / "lectures" / "doc.pdf.part").exists()


@pytest.mark.parametrize(
    "error_type", [TypeError, KeyError, AttributeError, RuntimeError, ValueError]
)
def test_downloader_propagates_internal_errors(tmp_path: Path, error_type: type[Exception]) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    error = error_type("内部错误")
    item = _file_item("doc.pdf")
    part = tmp_path / "unused.part"
    request = _FakeRequestContext(head=error, get=error)
    session = DownloadSession(_FakePage(error=error), request)
    for action in (
        lambda: session.probe(item),
        lambda: session._peek_head(item.url),
        lambda: session._try_browser_download(item.url, part),
        lambda: session._try_buffered(item.url, part),
    ):
        with pytest.raises(error_type) as got:
            action()
        assert got.value is error


def test_download_does_not_retry_after_internal_save_error(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    class BrokenDownload(_FakeDownload):
        def save_as(self, path: str) -> None:
            super().save_as(path)
            raise RuntimeError("写入后出错")

    request = _FakeRequestContext(head=_head_response(8))
    session = DownloadSession(_FakePage(download=BrokenDownload(b"partial")), request)
    with pytest.raises(RuntimeError, match="写入后出错"):
        session.download_item(_file_item("doc.pdf"), tmp_path, dry_run=False)
    assert request.calls == [("fetch", "HEAD")]
    assert session.browser_download_failed is False
    assert not list((tmp_path / "lectures").iterdir())


def test_download_discards_partial_buffered_file(tmp_path: Path, monkeypatch) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    write = Path.write_bytes

    def fail_write(path: Path, data: bytes) -> None:
        write(path, data[:1])
        raise OSError("磁盘已满")

    request = _FakeRequestContext(head=_head_response(8), get=_FakeAPIResponse(body=b"buffered"))
    session = DownloadSession(_FakePage(error=TimeoutError()), request)
    monkeypatch.setattr(Path, "write_bytes", fail_write)
    with pytest.raises(NetworkError, match="下载失败"):
        session.download_item(_file_item("doc.pdf"), tmp_path, dry_run=False)
    assert request.calls == [("fetch", "HEAD"), ("get", None)]
    assert not list((tmp_path / "lectures").iterdir())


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


def test_downloader_propagates_target_closed_at_all_boundaries() -> None:
    from playwright._impl._errors import TargetClosedError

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

    # 真实断线是 Playwright Error 的子类，不能被普通的下载异常处理分支吞掉。
    error = TargetClosedError("closed")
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

    # 断线以外的网络错误仍允许降级。
    ordinary = DownloadSession(object(), _BoomRequest(NetworkError("network")))
    name, size = ordinary.probe(item)
    assert name == "Tutorial 1" and size is None
    assert ordinary._peek_head(item.url) == b""
    assert ordinary._try_buffered(item.url, Path("unused3.part")) is False


def test_download_sanitizes_encoded_nul_and_continues(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 data"
    disposition = "attachment; filename*=UTF-8''bad%00name.pdf"
    request = _FakeRequestContext(head=_head_response(len(body), disposition=disposition))
    session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)
    for label, expected in (("Download", "bad_name.pdf"), ("next.pdf", "next.pdf")):
        result = session.download_item(_file_item(label), tmp_path, dry_run=False)
        assert result == ("downloaded", expected)
        assert (tmp_path / "lectures" / expected).read_bytes() == body
