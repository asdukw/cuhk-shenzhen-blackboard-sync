"""验证 run 的附件路径，并隔离课程根目录下由工具维护的文件。"""

from contextlib import nullcontext
from pathlib import Path

import pytest

from bb_sync.blackboard import downloader
from bb_sync.blackboard.models import ContentScan
from bb_sync.core import service
from bb_sync.core.errors import NetworkError
from conftest import file_snapshot
from test_downloader import (
    _FakeAPIResponse,
    _FakeDownload,
    _FakePage,
    _FakeRequestContext,
    _file_item,
)


def _remote(body: bytes):
    headers = {"content-length": str(len(body)), "etag": f'"{body.decode()}"'}
    response = _FakeAPIResponse(body=body, headers=headers)
    return _FakeRequestContext(head=response, get=response)


@pytest.mark.parametrize("status", [200, 204])
@pytest.mark.parametrize("fallback", [True, False])
def test_nonempty_attachment_cannot_be_skipped_as_empty(
    cli, courses, tmp_path, monkeypatch, status, fallback
):
    """预期非空，整块 GET 无正文。独立通道也失败时不能提示该课退役。"""
    courses[:] = courses[:1]
    item = _file_item("Slides.pdf")
    body = b"%PDF-v2"
    head = _FakeAPIResponse(headers={"etag": '"v2"', "content-length": str(len(body))})
    empty = _FakeAPIResponse(status=status, headers={"content-length": "0"})
    page = _FakePage(download=_FakeDownload(body if fallback else b""))
    request = _FakeRequestContext(head=head, get=empty)
    monkeypatch.setattr(page, "request", request, raising=False)
    monkeypatch.setattr(service.launcher, "open_page", lambda *a, **kw: nullcontext(page))
    monkeypatch.setattr(
        service.content, "scan_content_tree", lambda *a, **kw: ContentScan(files=[item], pages=1)
    )
    notices = [{"title": "Notice", "posted_on": "Posted on: July 1, 2020"}]
    monkeypatch.setattr(
        service, "_load_announcements", lambda *a, **kw: {courses[0].bb_id: notices}
    )
    result = cli(["--json", "run", "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert data["due_complete"] and not data["stale_courses"]
    assert page.expect_calls == 1 and [call[0] for call in request.calls] == ["fetch", "get"]
    assert data["empty"] == 0 and data["failed"] == int(not fallback)
    assert data["downloaded"] == int(fallback)
    assert not list(tmp_path.rglob("*.part"))
    if fallback:
        [saved] = data["files"]
        assert Path(saved["path"]).read_bytes() == body
    else:
        assert not data["files"] and not list(tmp_path.rglob("*.pdf"))


def test_nonempty_download_failure_keeps_previous_copy(tmp_path):
    item = _file_item("Slides.pdf")
    page = _FakePage(download=_FakeDownload(b""))
    session = downloader.DownloadSession(page, _remote(b"%PDF-v1"))
    assert session.download_item(item, tmp_path, False)[0] == "downloaded"
    path = session.saved_path
    assert path
    cache = downloader._version_path(tmp_path, item.url)
    before = file_snapshot(path), file_snapshot(cache)
    head = _FakeAPIResponse(headers={"etag": '"v2"', "content-length": "7"})
    request = _FakeRequestContext(head=head, get=_FakeAPIResponse(status=204))
    with pytest.raises(NetworkError):
        downloader.DownloadSession(page, request).download_item(item, tmp_path, False)
    assert (file_snapshot(path), file_snapshot(cache)) == before
    assert not list(tmp_path.rglob("*.part"))


def test_confirmed_empty_attachment_stays_empty(tmp_path):
    page = _FakePage(error=RuntimeError("空附件不应启动浏览器下载"))
    session = downloader.DownloadSession(page, _remote(b""))
    assert session.download_item(_file_item("Empty.pdf"), tmp_path, False) == ("empty", "Empty.pdf")
    assert not page.expect_calls and not list(tmp_path.rglob("*.pdf"))


@pytest.mark.parametrize("annotated", [False, True])
def test_run_reports_real_file_after_category_change(
    cli, courses, tmp_path, monkeypatch, annotated
):
    """同一 URL 由课件改为作业后，继续更新上轮实际落盘的文件或冲突副本。"""
    courses[:] = courses[:1]
    page = _FakePage(error=RuntimeError("使用整块 GET"))
    monkeypatch.setattr(service.launcher, "open_page", lambda *a, **kw: nullcontext(page))

    def run(body, category):
        monkeypatch.setattr(page, "request", _remote(body), raising=False)
        item = _file_item("HW1.pdf", category=category)
        monkeypatch.setattr(
            service.content,
            "scan_content_tree",
            lambda *a, **kw: ContentScan(files=[item], pages=1),
        )
        result = cli(["--json", "run", "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        assert data["downloaded"] == 1 and data["failed"] == 0
        [row] = data["files"]
        path = Path(row["path"])
        assert path.is_absolute() and path.is_file()
        assert path.read_bytes() == body
        assert row["name"] == path.relative_to(tmp_path / courses[0].slug).as_posix()
        assert row["category"] == category
        return path

    original = current = run(b"v1", "lectures")
    if annotated:
        original.write_bytes(b"my notes")
        current = run(b"v2", "lectures")
        assert current != original
    assert run(b"v3", "assignments") == current
    if annotated:
        assert original.read_bytes() == b"my notes"


@pytest.mark.parametrize("name", ["grades.md", "announcements.md", ".bb-sync-course.json"])
def test_index_excludes_generated_files_only_at_course_root(tmp_path, name):
    """根文件也不能经大文件体积索引被接管。同名的正常课件仍可被索引。"""
    root_file = tmp_path / name
    root_file.write_bytes(b"X" * (downloader.SIZE_DEDUP_THRESHOLD + 1))
    assert root_file not in downloader.build_index(tmp_path).values()
    attachment = tmp_path / "lectures" / name
    attachment.parent.mkdir()
    attachment.write_bytes(root_file.read_bytes())
    assert downloader.build_index(tmp_path)[name] == attachment


@pytest.mark.parametrize("name", ["grades.md", "announcements.md", ".bb-sync-course.json"])
@pytest.mark.parametrize("legacy", [False, True])
def test_download_never_adopts_generated_files(tmp_path, name, legacy):
    """首轮正文完全相同，次轮远端更新。旧版缓存指向根文件也必须纠正。"""
    item = _file_item(name)
    root_file = tmp_path / name
    root_file.write_bytes(b"v1")
    before = file_snapshot(root_file)
    key = downloader._version_path(tmp_path, item.url)
    if legacy:
        assert downloader._write_version(
            key, root_file, 2, downloader._file_digest(root_file), {"etag": '"v1"'}, verified=True
        )
    paths = []
    for body in (b"v1", b"v2"):
        session = downloader.DownloadSession(_FakePage(error=RuntimeError()), _remote(body))
        session.download_item(item, tmp_path, False, downloader.build_index(tmp_path))
        assert file_snapshot(root_file) == before
        record = downloader._read_version(key)
        assert record is not None
        paths.append(Path(record["path"]))
        assert paths[-1].read_bytes() == body
    assert paths[0] == paths[1] != root_file
