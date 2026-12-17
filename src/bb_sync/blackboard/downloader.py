"""附件下载：文件名推断、类型嗅探、增量去重、浏览器原生流式落盘。

服务器常返回 ``application/octet-stream``，且 BB 条目标题往往没有扩展名
（就叫 "Lec 01"），所以文件名按以下优先级推断：

1. 链接文本
2. ``Content-Disposition`` 里的 ``filename``
3. URL 末段

再依次用 ``Content-Type`` → **文件头嗅探** → URL 末段后缀 补全扩展名。

下载分两步走：

- **探测**：``HEAD`` 拿文件名、大小与版本标识；已验证版本一致时跳过文件体。
- **下载**：确实需要新文件时，用页面里的 ``<a download>`` 触发 Chrome 自身下载，
  由浏览器把文件**直接流式写到磁盘**（不再把整个文件读进内存）。落盘统一先写
  ``.part`` 再 ``os.replace`` 原子替换。

选择浏览器通道而不是自建 HTTP 客户端的原因：下载与登录共用同一套浏览器网络栈和
cookie，不会出现「浏览器能下、脚本直连被 TLS/代理拒绝」这类不一致（实测踩到过）。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import mimetypes
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import unquote

from bb_sync import paths
from bb_sync.blackboard.models import FileItem
from bb_sync.blackboard.scraper import sanitize_filename
from bb_sync.core.errors import NetworkError

#: 作业编号，用于归入 ``assignments/hwN/``
HW_NUM = re.compile(r"(?:hw|home\s*work|set|assignment)\D{0,3}(\d{1,2})", re.I)

#: 大于该体积的文件才参与「体积+后缀」候选查找，内容相同后才去重
SIZE_DEDUP_THRESHOLD = 50_000

#: 视为「没给出真实扩展名」的后缀
_UNKNOWN_SUFFIXES = {".bin", ".exe", ".dat"}

#: 未完成下载的临时文件后缀；``build_index`` 会忽略它
PART_SUFFIX = ".part"

#: 判断类型/去重所需的最少字节数（覆盖 ipynb 的 ``"cells"`` 探测窗口）
SNIFF_BYTES = 4096

#: HEAD 探测 / 嗅探文件头的超时（毫秒）
PROBE_TIMEOUT_MS = 30_000

#: 等待浏览器「开始下载」的超时（毫秒）；超时即认为浏览器通道不可用并熔断
DOWNLOAD_START_TIMEOUT_MS = 15_000

#: 兜底路线整块读取的超时（毫秒）
BUFFERED_TIMEOUT_MS = 60_000

#: 在页面里触发浏览器下载：同源 URL + download 属性，无论服务端是否 attachment 都会下载
_TRIGGER_DOWNLOAD_JS = """
(url) => {
  const a = document.createElement('a');
  a.href = url;
  a.download = '';
  a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  a.remove();
}
"""


def sniff_ext(body: bytes) -> str | None:
    """按文件头嗅探真实类型（服务器常返回 application/octet-stream）。"""
    if body.startswith(b"%PDF"):
        return ".pdf"
    if body.startswith(b"PK\x03\x04"):
        return ".zip"
    if body.startswith(b"\xd0\xcf\x11\xe0"):
        return ".doc"
    head = body[:400].lstrip()
    if head.startswith(b"{"):
        if b'"cells"' in body[:4000]:
            return ".ipynb"
        return ".json"
    if head.startswith(b"<?xml") or head.lower().startswith(b"<html"):
        return ".xml"
    if body.startswith(b"\x1f\x8b"):
        return ".gz"
    return None


def _name_from_disposition(headers) -> str | None:
    """从 ``Content-Disposition`` 提取文件名。"""
    cd = str(headers.get("content-disposition", "") or "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd, re.I)
    return unquote(m.group(1)) if m else None


def _guess_extension(ctype: str, body: bytes, url: str) -> str | None:
    """推断扩展名：Content-Type → 文件头 → URL 末段。"""
    guess = mimetypes.guess_extension(ctype) if ctype else None
    if guess in {None, ".bin", ".exe"}:
        guess = sniff_ext(body)
    if not guess:
        tail = unquote(url.split("?")[0].rsplit("/", 1)[-1])
        if "." in tail[-6:]:
            guess = "." + tail.rsplit(".", 1)[-1].lower()
    return guess


def _finalize_name(item: FileItem, headers, head: bytes, url: str) -> str:
    """由链接文本 / Content-Disposition / URL 推断并补全最终文件名。"""
    name = (item.name or "").strip()
    if not name or name.lower() in {"download", "untitled", "link"}:
        name = _name_from_disposition(headers) or sanitize_filename(
            unquote(url.split("?")[0].rsplit("/", 1)[-1]) or "file"
        )

    if not Path(name).suffix or Path(name).suffix.lower() in _UNKNOWN_SUFFIXES:
        ctype = str(headers.get("content-type", "") or "").split(";")[0].strip()
        guess = _guess_extension(ctype, head, url)
        if guess:
            base = name.rsplit(".", 1)[0] if Path(name).suffix else name
            name = base + guess

    return sanitize_filename(name)


def _name_needs_sniff(name: str) -> bool:
    """文件名是否还缺一个可信扩展名（需要读文件头来嗅探）。"""
    suffix = Path(name).suffix.lower()
    return not suffix or suffix in _UNKNOWN_SUFFIXES


def build_index(course_dir: Path) -> dict[str, Path]:
    """索引课程目录下已有文件，用于增量去重。

    - 键 1：``文件名（小写）`` → 路径
    - 键 2：``__size__<体积><后缀>`` → 路径（仅大文件，内容仍需验证）

    ``.part`` 等未完成的临时文件不参与索引，避免被误判成「已存在」。
    """
    index: dict[str, Path] = {}
    if not course_dir.exists():
        return index
    for path in course_dir.rglob("*"):
        if not path.is_file() or ".git" in path.parts or ".venv" in path.parts:
            continue
        if path.name.endswith(PART_SUFFIX):
            continue
        index.setdefault(path.name.lower(), path)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size > SIZE_DEDUP_THRESHOLD:
            index.setdefault(f"__size__{size}{path.suffix.lower()}", path)
    return index


def _remember(index: dict[str, Path] | None, name: str, path: Path, size: int) -> None:
    """把本次新落盘的文件写回索引，供同一轮后续条目去重。"""
    if index is None:
        return
    index[name.lower()] = path
    if size > SIZE_DEDUP_THRESHOLD:
        index.setdefault(f"__size__{size}{path.suffix.lower()}", path)


def _index_match(index: dict[str, Path] | None, name: str, size: int | None) -> Path | None:
    """按文件名或体积找内容比对候选，不能据此认定服务器版本一致。"""
    if not index:
        return None
    found = index.get(name.lower())
    if found is not None:
        return found
    if size is not None and size > SIZE_DEDUP_THRESHOLD:
        return index.get(f"__size__{size}{Path(name).suffix.lower()}")
    return None


def _content_length(headers) -> int | None:
    """读取 ``Content-Length``；缺失或非法时返回 None。"""
    raw = headers.get("content-length")
    if raw is None:
        return None
    try:
        size = int(str(raw).strip())
        return size if size >= 0 else None
    except ValueError:
        return None


def _file_digest(path: Path) -> str:
    """流式计算摘要，避免大附件整体读入内存。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _version_path(course_dir: Path, url: str) -> Path:
    """不同课程与 URL 分别记录版本，课程文件夹内只保留用户文件。"""
    key = hashlib.sha256(f"{course_dir.resolve()}\n{url}".encode()).hexdigest()
    return paths.BB_SYNC_HOME / "downloads" / f"{key}.json"


def _read_version(path: Path) -> dict | None:
    """缺失、损坏或旧格式记录均按未验证处理。"""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    fields = ("path", "sha256", "etag", "last-modified")
    if not all(isinstance(record.get(key), str) for key in fields):
        return None
    if not isinstance(record.get("size"), int) or record["size"] < 0:
        return None
    return record


def _write_version(path: Path, local: Path, size: int, digest: str, headers: dict) -> None:
    """成功校验后原子保存版本；缓存写入失败时下轮重新验证即可。"""
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, filename = tempfile.mkstemp(dir=path.parent, suffix=PART_SUFFIX)
        temporary = Path(filename)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "path": str(local.resolve()),
                    "size": size,
                    "sha256": digest,
                    "etag": headers.get("etag", ""),
                    "last-modified": headers.get("last-modified", ""),
                },
                stream,
            )
        os.replace(temporary, path)
    except OSError:
        pass
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()


def _version_matches(local: Path, size: int | None, record: dict | None, headers: dict) -> bool:
    """服务器版本标识与已验证本地内容同时一致，才允许省略文件体。"""
    if record is None or record["path"] != str(local.resolve()):
        return False
    validators = ("etag", "last-modified")
    if not any(headers.get(key) for key in validators):
        return False
    if any(record[key] != headers.get(key, "") for key in validators):
        return False
    try:
        local_size = local.stat().st_size
        if local_size != record["size"] or (size is not None and size != local_size):
            return False
        return _file_digest(local) == record["sha256"]
    except OSError:
        return False


def category_dir(course_dir: Path, item: FileItem) -> Path:
    """条目落盘目录；作业按 hwN 归档，对齐已有目录习惯。

    对外的唯一含义是「这个条目会写到哪里」，汇总明细与真实写入共用它。
    """
    cat_dir = course_dir / item.category
    if item.category == "assignments" and item.name:
        m = HW_NUM.search(item.name)
        if m:
            cat_dir = cat_dir / f"hw{int(m.group(1))}"
    return cat_dir


def relative_path(path: Path, course_dir: Path) -> str:
    """相对课程目录的展示路径；跨盘等取不到相对路径时退回文件名。"""
    try:
        return str(path.relative_to(course_dir)).replace("\\", "/")
    except ValueError:
        return path.name


class DownloadSession:
    """一次同步复用的下载器（浏览器原生通道 + 整块读取兜底）。

    - ``probe`` 用 HEAD 拿文件名/大小，已验证的服务器版本一致时省略文件体
    - 需要新下载时优先用浏览器原生下载，由 Chrome 直接流式写盘
    - 浏览器下载在本轮首次失败后熔断，后续文件直接走整块读取，不再重复等待超时
    """

    def __init__(self, page, request_ctx) -> None:
        self.page = page
        self.request = request_ctx
        self.browser_download_failed = False
        self._probe_headers: dict[str, dict] = {}

    def probe(self, item: FileItem) -> tuple[str, int | None]:
        """探测文件名与大小：HEAD 优先，名字缺扩展名时才补读文件头。"""
        headers: dict = {}
        try:
            resp = self.request.fetch(
                item.url,
                method="HEAD",
                headers={"Cache-Control": "no-cache"},
                timeout=PROBE_TIMEOUT_MS,
            )
            if 200 <= resp.status < 300:
                headers = {key.lower(): value for key, value in resp.headers.items()}
        except Exception:
            headers = {}
        self._probe_headers[item.url] = headers

        head = b""
        name = _finalize_name(item, headers, head, item.url)
        if _name_needs_sniff(name):
            head = self._peek_head(item.url)
            if head:
                name = _finalize_name(item, headers, head, item.url)
        return name, _content_length(headers)

    def _peek_head(self, url: str) -> bytes:
        """读取文件头用于嗅探；服务端支持 Range 时只取几 KB。"""
        try:
            resp = self.request.get(
                url, headers={"Range": f"bytes=0-{SNIFF_BYTES - 1}"}, timeout=PROBE_TIMEOUT_MS
            )
            return resp.body()[:SNIFF_BYTES]
        except Exception:
            return b""

    def download_item(
        self,
        item: FileItem,
        course_dir: Path,
        dry_run: bool,
        index: dict[str, Path] | None = None,
    ) -> tuple[str, str]:
        """下载单个条目，返回 ``(状态, 名称)``。

        状态取值：``downloaded`` / ``exists`` / ``would-download`` / ``empty``。
        """
        cat_dir = category_dir(course_dir, item)
        name, size = self.probe(item)
        target = cat_dir / name
        already = target if target.is_file() else None
        headers = self._probe_headers.get(item.url, {})
        version_path = _version_path(course_dir, item.url)
        record = _read_version(version_path)
        if already is None and record is not None:
            cached = Path(record["path"])
            if cached.is_relative_to(course_dir.resolve()) and cached.is_file():
                already = cached
        if already is None:
            already = _index_match(index, name, size)
        if already is not None and _version_matches(already, size, record, headers):
            return (
                "exists",
                target.name if already == target else relative_path(already, course_dir),
            )
        if dry_run:
            return ("would-download", name)
        if size == 0:
            return ("empty", name)

        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, filename = tempfile.mkstemp(
            prefix=".bb-sync-", suffix=PART_SUFFIX, dir=target.parent
        )
        os.close(descriptor)
        part = Path(filename)
        try:
            if not self._fetch_body(item.url, part):
                raise NetworkError(f"下载失败：{name}", "检查网络或登录态后重试 bb-sync run")

            written = part.stat().st_size
            if written == 0:
                return ("empty", name)
            if size is not None and written != size:
                raise NetworkError(
                    f"下载不完整：{name}（预期 {size} 字节，实际 {written} 字节）",
                    "文件未落盘，重试 bb-sync run 即可",
                )
            with part.open("rb") as stream:
                head = (
                    stream.read(SNIFF_BYTES).lstrip().removeprefix(b"\xef\xbb\xbf").lstrip().lower()
                )
            ctype = mimetypes.guess_type(name)[0] or ""
            if not ctype.startswith("text/") and head.startswith((b"<!doctype html", b"<html")):
                raise NetworkError(f"下载返回了网页内容：{name}", "检查登录态后重试 bb-sync run")

            digest = _file_digest(part)
            if (
                already is not None
                and already.is_file()
                and already.stat().st_size == written
                and _file_digest(already) == digest
            ):
                _write_version(version_path, already, written, digest, headers)
                _remember(index, name, already, written)
                return (
                    "exists",
                    target.name if already == target else relative_path(already, course_dir),
                )

            try:
                os.replace(part, target)
            except PermissionError as exc:
                raise NetworkError(
                    f"无法替换文件：{name}",
                    "关闭占用文件的阅读器并确认目录写入权限后重试 bb-sync run",
                ) from exc
            _write_version(version_path, target, written, digest, headers)
            _remember(index, name, target, written)
            return ("downloaded", name)
        finally:
            with contextlib.suppress(OSError):
                part.unlink()

    def _fetch_body(self, url: str, part: Path) -> bool:
        """取回文件体：优先浏览器原生下载，失败后本轮改用整块读取。"""
        if not self.browser_download_failed:
            if self._try_browser_download(url, part):
                return True
            self.browser_download_failed = True
        return self._try_buffered(url, part)

    def _try_browser_download(self, url: str, part: Path) -> bool:
        """用页面里的 ``<a download>`` 触发浏览器下载，由 Chrome 流式写盘。"""
        try:
            with self.page.expect_download(timeout=DOWNLOAD_START_TIMEOUT_MS) as info:
                self.page.evaluate(_TRIGGER_DOWNLOAD_JS, url)
            download = info.value
            download.save_as(str(part))
            if download.failure() or not part.exists():
                raise OSError("浏览器下载未完成")
            return True
        except Exception:
            with contextlib.suppress(OSError):
                part.unlink()
            return False

    def _try_buffered(self, url: str, part: Path) -> bool:
        """兜底：用请求上下文整块读取后写盘。"""
        try:
            resp = self.request.get(
                url, headers={"Cache-Control": "no-cache"}, timeout=BUFFERED_TIMEOUT_MS
            )
            if not 200 <= resp.status < 300:
                return False
            part.write_bytes(resp.body())
        except Exception:
            return False
        return True


__all__ = [
    "BUFFERED_TIMEOUT_MS",
    "DOWNLOAD_START_TIMEOUT_MS",
    "DownloadSession",
    "HW_NUM",
    "PART_SUFFIX",
    "PROBE_TIMEOUT_MS",
    "SIZE_DEDUP_THRESHOLD",
    "SNIFF_BYTES",
    "build_index",
    "category_dir",
    "relative_path",
    "sniff_ext",
]
