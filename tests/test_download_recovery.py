"""附件传输期间的本地变化与多来源共享记录恢复。"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from bb_sync.blackboard import downloader
from bb_sync.core.output import Console
from test_downloader import _FakeAPIResponse, _FakePage, _FakeRequestContext, _file_item

_OLD = b"%PDF-1.7\nold"
_NEW = b"%PDF-1.7\nnew"
_NOTE = b"%PDF-1.7\npen"
_BASE = "https://bb.invalid/"


def _sync(
    root: Path,
    source: str,
    body: bytes,
    *,
    during: Callable[[], None] | None = None,
    validators: bool = True,
) -> str:
    """每次使用新会话，稳定地在取回正文时插入一次用户保存或其他同步。"""
    headers = {"content-length": str(len(body))}
    if validators:
        headers["etag"] = {_OLD: '"v1"', _NOTE: '"pen"'}.get(body, '"v2"')

    class Response(_FakeAPIResponse):
        def body(self) -> bytes:
            if during:
                during()
            return super().body()

    request = _FakeRequestContext(
        head=_FakeAPIResponse(headers=headers), get=Response(body=body, headers=headers)
    )
    session = downloader.DownloadSession(
        _FakePage(error=RuntimeError("仅使用离线 GET")), request, Console(quiet=True)
    )
    item = _file_item("Slides.pdf", url=_BASE + source)
    status, _ = session.download_item(item, root, False, index=downloader.build_index(root))
    return status


def _saved(root: Path, source: str, body: bytes) -> Path:
    record = downloader._read_version(downloader._version_path(root, _BASE + source))
    assert record and record["sha256"] == hashlib.sha256(body).hexdigest()
    path = Path(record["path"])
    assert path.read_bytes() == body
    return path


@pytest.mark.parametrize("change", ["annotate", "replace", "move"])
def test_change_during_transfer_preserves_original(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    assert _sync(tmp_path, "a", _OLD) == "downloaded"
    target = _saved(tmp_path, "a", _OLD)
    before = target.stat()
    backup = target.with_name("Notes.pdf")

    def edit() -> None:
        if change == "move":
            target.rename(backup)
            return
        if change == "replace":
            # 文件名、长度、摘要和 mtime 都不变，只有文件身份变化。
            backup.write_bytes(_OLD)
            backup.replace(target)
        else:
            target.write_bytes(_NOTE)
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert _sync(tmp_path, "a", _NEW, during=edit) == "downloaded"
    remote = _saved(tmp_path, "a", _NEW)
    assert remote != target and remote.name in capsys.readouterr().err
    if change == "move":
        assert not target.exists() and backup.read_bytes() == _OLD
    else:
        assert target.read_bytes() == (_NOTE if change == "annotate" else _OLD)
    assert _sync(tmp_path, "a", _NEW) == "exists"
    assert _saved(tmp_path, "a", _NEW) == remote
    assert not list(tmp_path.rglob("*.part"))


def test_first_download_cannot_overwrite_another_session(tmp_path: Path) -> None:
    """A 开始时路径空闲，B 在 A 的 GET 期间先完成同名文件的首次写入。"""
    first = []

    def finish_b() -> None:
        first.append(_sync(tmp_path, "b", _OLD))

    assert _sync(tmp_path, "a", _NEW, during=finish_b) == "downloaded"
    assert first == ["downloaded"]
    old = _saved(tmp_path, "b", _OLD)
    new = _saved(tmp_path, "a", _NEW)
    assert old != new
    assert _sync(tmp_path, "b", _OLD) == _sync(tmp_path, "a", _NEW) == "exists"
    assert _saved(tmp_path, "b", _OLD) == old and _saved(tmp_path, "a", _NEW) == new


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_new_source_matching_local_notes_preserves_original(tmp_path: Path, order: str) -> None:
    """B 首版与 A 的本地批注相同，B 后续更新仍须保留原位批注。"""
    assert _sync(tmp_path, "a", _OLD) == "downloaded"
    original = _saved(tmp_path, "a", _OLD)
    original.write_bytes(_NOTE)
    modified = original.stat().st_mtime_ns

    for body in (_NOTE, _NEW):
        for source in order:
            _sync(tmp_path, source, _OLD if source == "a" else body)

    assert original.read_bytes() == _NOTE
    assert original.stat().st_mtime_ns == modified
    remote = _saved(tmp_path, "b", _NEW)
    assert remote != original
    for source in order:
        assert _sync(tmp_path, source, _OLD if source == "a" else _NEW) == "exists"
    assert original.read_bytes() == _NOTE
    assert _saved(tmp_path, "b", _NEW) == remote
    assert set(tmp_path.rglob("*.pdf")) == {original, remote}


@pytest.mark.parametrize("state", ["legacy", "verified", "missing"])
@pytest.mark.parametrize("order", ["ab", "ba"])
def test_recover_diverged_shared_versions(tmp_path: Path, state: str, order: str) -> None:
    assert _sync(tmp_path, "a", _OLD) == "downloaded"
    assert _sync(tmp_path, "b", _OLD) == "exists"
    shared = _saved(tmp_path, "a", _OLD)
    assert _saved(tmp_path, "b", _OLD) == shared
    if state == "missing":
        shared.unlink()
    else:
        # 旧下载器曾把 A 的新正文直接写入共享路径，B 的记录仍指向旧正文。
        shared.write_bytes(_NEW)
        for source in "ab":
            path = downloader._version_path(tmp_path, _BASE + source)
            record = json.loads(path.read_text(encoding="utf-8"))
            if source == "a":
                record.update(sha256=hashlib.sha256(_NEW).hexdigest(), etag='"v2"')
            if state == "legacy":
                record.pop("verified", None)
            path.write_text(json.dumps(record), encoding="utf-8")

    versions = {"a": _NEW, "b": _OLD}
    for source in order:
        _sync(tmp_path, source, versions[source])
    paths = {s: _saved(tmp_path, s, body) for s, body in versions.items()}
    assert paths["a"] != paths["b"]
    if state != "missing":
        assert paths["a"] == shared
    for source in reversed(order):
        assert _sync(tmp_path, source, versions[source]) == "exists"
        assert _saved(tmp_path, source, versions[source]) == paths[source]
    assert set(tmp_path.rglob("*.pdf")) == set(paths.values())


@pytest.mark.parametrize("validators", [True, False])
def test_single_source_annotations_are_not_missing_versions(
    tmp_path: Path, validators: bool
) -> None:
    assert _sync(tmp_path, "a", _OLD, validators=validators) == "downloaded"
    target = _saved(tmp_path, "a", _OLD)
    target.write_bytes(_NOTE)
    assert _sync(tmp_path, "a", _OLD, validators=validators) == "exists"
    assert target.read_bytes() == _NOTE and list(tmp_path.rglob("*.pdf")) == [target]


def test_restore_after_owner_updates_again(tmp_path: Path) -> None:
    """A 的 v2 曾误盖 B 的 v1，恢复时 A 已经又发布了 v3。"""
    assert _sync(tmp_path, "a", _OLD) == "downloaded"
    assert _sync(tmp_path, "b", _OLD) == "exists"
    shared = _saved(tmp_path, "a", _OLD)
    shared.write_bytes(_NEW)
    version = downloader._version_path(tmp_path, _BASE + "a")
    record = json.loads(version.read_text(encoding="utf-8"))
    record.update(sha256=hashlib.sha256(_NEW).hexdigest(), etag='"v2"')
    version.write_text(json.dumps(record), encoding="utf-8")
    third = b"%PDF-1.7\nv3!"
    assert _sync(tmp_path, "a", third, validators=False) == "downloaded"
    assert _sync(tmp_path, "b", _OLD) == "downloaded"
    assert _saved(tmp_path, "b", _OLD) != _saved(tmp_path, "a", third)
    assert _sync(tmp_path, "b", _OLD) == "exists"


def test_local_save_during_cache_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _sync(tmp_path, "a", _OLD) == "downloaded"
    original = _saved(tmp_path, "a", _OLD)
    glob = Path.glob
    cache = downloader._version_path(tmp_path, _BASE + "a").parent

    def edit(path, pattern, *args, **kwargs):
        if path == cache and pattern == "*.json":
            original.write_bytes(_NOTE)
        return glob(path, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", edit)
    assert _sync(tmp_path, "a", _NEW) == "downloaded"
    assert original.read_bytes() == _NOTE
    assert _saved(tmp_path, "a", _NEW) != original


def test_late_response_does_not_revert_another_session(tmp_path: Path) -> None:
    def first() -> None:
        assert _sync(tmp_path, "a", _NEW) == "downloaded"

    assert _sync(tmp_path, "a", _OLD, during=first) == "downloaded"
    assert _saved(tmp_path, "a", _NEW).name == "Slides.pdf"
    assert {p.read_bytes() for p in tmp_path.rglob("*.pdf")} == {_NEW, _OLD}
    assert _sync(tmp_path, "a", _NEW) == "exists"


def test_new_file_on_drive_without_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "不支持硬链接")

    monkeypatch.setattr(os, "link", unsupported)
    assert _sync(tmp_path, "a", _OLD) == "downloaded"
    assert _sync(tmp_path, "b", _NEW) == "downloaded"
    assert _saved(tmp_path, "a", _OLD) != _saved(tmp_path, "b", _NEW)
    assert not list(tmp_path.rglob("*.part"))
