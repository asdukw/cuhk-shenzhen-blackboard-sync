"""附件下载：文件名推断、类型嗅探、版本核验、浏览器原生流式落盘。

服务器常返回 ``application/octet-stream``，且 BB 条目标题往往没有扩展名
（就叫 "Lec 01"），所以文件名按以下优先级推断：

1. 链接文本
2. ``Content-Disposition`` 里的 ``filename``
3. URL 末段

再依次用 ``Content-Type`` → **文件头嗅探** → URL 末段后缀 补全扩展名。

下载分两步走：

- **探测**：``HEAD`` 拿文件名、大小与版本标识；名字缺扩展名时才补读文件头。
- **下载**：需要新文件时用页面里的 ``<a download>`` 触发 Chrome 自身下载，
  由浏览器把文件**直接流式写到磁盘**（不再把整个文件读进内存）。落盘统一先写
  ``.part`` 再 ``os.replace`` 原子替换。

版本记录保存在 ``~/.bb-sync/downloads/``，按课程目录与附件 URL 隔离，记下上次
核验过的本地摘要与远端版本标识（ETag / Last-Modified）。同步时按下面的规则处理：

======================  ==================  ======================================
本地文件                远端文件            行为
======================  ==================  ======================================
未修改                  未更新              跳过，只发一次 HEAD
未修改                  已更新              下载完整新版本后原子替换
已修改                  未更新              保留本地修改，不覆盖
已修改                  已更新              保留本地修改，远端版本另存并提示
无历史记录              内容不同            保留原文件，远端版本另存并提示
======================  ==================  ======================================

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
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote

from bb_sync import paths
from bb_sync.blackboard.models import FileItem
from bb_sync.blackboard.scraper import sanitize_filename
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import NetworkError
from bb_sync.core.output import Console

#: 作业编号，用于归入 ``assignments/hwN/``。
#: 英文前缀要求左侧不是字母，避免 ``dataset1`` / ``reset2`` / ``subset3`` 里的
#: ``set`` 被当成题号；同时允许 ``DDA5002HW1`` 这类前面紧跟课程代码的写法。
HW_NUM = re.compile(
    r"(?<![A-Za-z])(?:hw|home\s*work|assignment|(?:problem\s*)?set|作业)"
    r"\s*#?\s*(\d{1,2})(?!\d)",
    re.I,
)

#: 大于该体积的文件才参与「体积+后缀」候选查找，内容相同后才去重
SIZE_DEDUP_THRESHOLD = 50_000

#: 视为「没给出真实扩展名」的后缀
_UNKNOWN_SUFFIXES = {".bin", ".exe", ".dat"}

#: 链接文本只是占位名时，真实文件名要从响应头/URL 推断
_PLACEHOLDER_NAMES = frozenset({"download", "untitled", "link"})

#: 这些目录本来就不参与课程索引；在遍历层剪枝，避免进入 .venv/.git 白扫文件。
_INDEX_IGNORED_DIRS = frozenset({".git", ".venv"})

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

#: 版本记录里视为「远端版本标识」的响应头
_VERSION_KEYS = ("etag", "last-modified")

#: 本身就是 HTML 课件的后缀；其余后缀收到 HTML 正文一律按登录页处理
_HTML_SUFFIXES = frozenset({".html", ".htm", ".xhtml"})

#: 登录页 / SSO 拦截页的特征
_LOGIN_MARKERS = (
    b"usernameinput",
    b"passwordinput",
    b"adfs",
    b"login.microsoftonline",
    b'id="login"',
)
_LOGIN_URL_TOKENS = ("/login", "adfs", "/sso", "login.microsoftonline")

#: ``Content-Range: bytes 0-99/100``
_CONTENT_RANGE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.I)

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
    if not name or name.lower() in _PLACEHOLDER_NAMES:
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


def _iter_pruned_paths(course_dir: Path) -> Iterator[Path]:
    """按原先 ``rglob("*")`` 的顺序产出路径，但跳过 ``.git`` / ``.venv`` 目录。

    pathlib 的 ``rglob`` 对 ``**`` 的遍历顺序是：先产出当前目录的直接子项，
    再按 scandir 顺序逐个目录产出其子项并把目录压栈（LIFO 继续）。这里复刻
    同一顺序，确保同名文件在索引里仍由同一路径先占位；区别只是被忽略目录
    在产出其子项/入栈前就被剪掉，不会白扫其中大量文件。
    """
    try:
        with os.scandir(course_dir) as iterator:
            root_entries = list(iterator)
    except OSError:
        return
    for entry in root_entries:
        yield Path(entry.path)

    stack = [course_dir]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = list(iterator)
        except OSError:
            continue
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            if not is_dir or entry.name in _INDEX_IGNORED_DIRS:
                continue
            child_dir = Path(entry.path)
            try:
                with os.scandir(child_dir) as iterator:
                    child_entries = list(iterator)
            except OSError:
                child_entries = []
            for child in child_entries:
                yield Path(child.path)
            stack.append(child_dir)


def build_index(course_dir: Path) -> dict[str, Path]:
    """索引课程目录下已有文件，用于增量去重。

    - 键 1：``文件名（小写）`` → 路径
    - 键 2：``__size__<体积><后缀>`` → 路径（仅大文件，内容仍需验证）

    ``.part`` 等未完成的临时文件不参与索引，避免被误判成「已存在」。
    遍历时直接剪掉 ``.git`` / ``.venv`` 目录，避免进入其中白扫大量非课程文件。
    """
    index: dict[str, Path] = {}
    if not course_dir.exists():
        return index
    if _INDEX_IGNORED_DIRS.intersection(course_dir.parts):
        return index
    for path in _iter_pruned_paths(course_dir):
        if not path.is_file() or path.name.endswith(PART_SUFFIX):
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
    index.setdefault(name.lower(), path)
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


def _lower_headers(resp) -> dict[str, str]:
    """把响应头统一成小写键，便于与版本记录比较。"""
    return {str(key).lower(): str(value) for key, value in resp.headers.items()}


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


def _write_version(
    path: Path, local: Path, size: int, digest: str, headers: dict[str, str] | None
) -> None:
    """成功校验后原子保存版本；缓存写入失败时下轮重新验证即可。"""
    temporary: Path | None = None
    headers = headers or {}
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
                    "etag": str(headers.get("etag", "") or ""),
                    "last-modified": str(headers.get("last-modified", "") or ""),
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


def _is_within(path: str, root: Path) -> bool:
    """记录里的本地路径是否仍位于当前课程目录内（课程目录可能被移动）。"""
    try:
        return Path(path).resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _remote_state(record: dict | None, headers: dict, size: int | None) -> str:
    """远端相对上次核验的状态：``same`` / ``changed`` / ``unknown``。"""
    if record is None:
        return "unknown"
    if size is not None and size != record["size"]:
        return "changed"
    compared = False
    for key in _VERSION_KEYS:
        remote = str(headers.get(key, "") or "")
        stored = str(record.get(key, "") or "")
        if not remote or not stored:
            continue
        compared = True
        if remote != stored:
            return "changed"
    return "same" if compared else "unknown"


def _local_matches_record(local: Path, record: dict, digest: str | None) -> bool:
    """本地文件是否仍是上次核验过的内容（没有被用户改动）。"""
    if digest is None:
        return False
    try:
        return local.stat().st_size == record["size"] and digest == record["sha256"]
    except OSError:
        return False


def _partial_response_complete(headers: dict[str, str], length: int) -> bool:
    """206 响应是否覆盖了整个文件，避免半截内容被当作完整附件。"""
    match = _CONTENT_RANGE.fullmatch(str(headers.get("content-range", "")).strip())
    if match is None:
        return False
    start, end, total = match.groups()
    if total == "*":
        return False
    return int(start) == 0 and int(end) == int(total) - 1 and int(total) == length


def _looks_like_login_page(head: bytes, name: str, content_type: str, final_url: str) -> bool:
    """下载到的 HTML 是否其实是登录页 / 拦截页，而不是要保存的课件。"""
    declared = content_type.split(";")[0].strip().lower()
    html_response = head.startswith((b"<!doctype html", b"<html")) or declared in {
        "text/html",
        "application/xhtml+xml",
    }
    if not html_response:
        return False
    if any(marker in head for marker in _LOGIN_MARKERS):
        return True
    lowered_url = (final_url or "").lower()
    if any(token in lowered_url for token in _LOGIN_URL_TOKENS):
        return True
    # 正常的 HTML 课件放行；非 HTML 课件却收到 HTML 响应（包括 .csv 等文本附件）按登录页处理
    return Path(name).suffix.lower() not in _HTML_SUFFIXES


def _conflict_target(target: Path, url: str) -> Path:
    """给冲突的远端版本一个按 URL 摘要区分的稳定文件名。"""
    tag = f" ({hashlib.sha256(url.encode()).hexdigest()[:8]})"
    suffix = target.suffix
    stem = target.name[: -len(suffix)] if suffix else target.name
    return target.with_name(f"{stem}{tag}{suffix}")


def category_dir(course_dir: Path, item: FileItem, *, name: str | None = None) -> Path:
    """条目落盘目录；作业按 hwN 归档，对齐已有目录习惯。

    ``name`` 可传入探测后的真实文件名（页面显示名可能只是 "Download" 或不含编号）；
    对外的唯一含义是「这个条目会写到哪里」，汇总明细与真实写入共用它。
    """
    cat_dir = course_dir / item.category
    target_name = name or item.name
    if item.category == "assignments" and target_name:
        m = HW_NUM.search(target_name)
        if m:
            cat_dir = cat_dir / f"hw{int(m.group(1))}"
    return cat_dir


def relative_path(path: Path, course_dir: Path) -> str:
    """相对课程目录的展示路径；跨盘等取不到相对路径时退回文件名。"""
    try:
        return str(path.relative_to(course_dir)).replace("\\", "/")
    except ValueError:
        return path.name


def _display_name(target: Path, natural: Path, course_dir: Path) -> str:
    """命中已有文件时的展示名：就是自然落点给文件名，否则给相对路径。"""
    try:
        same = target.resolve() == natural.resolve()
    except OSError:
        same = target == natural
    return target.name if same else relative_path(target, course_dir)


class DownloadSession:
    """一次同步复用的下载器（浏览器原生通道 + 整块读取兜底）。

    - ``probe`` 用 HEAD 拿文件名/大小与版本标识；名字缺扩展名时才补读文件头
    - 需要新下载时优先用浏览器原生下载，由 Chrome 直接流式写盘
    - 浏览器下载在本轮首次失败后熔断，后续文件直接走整块读取，不再重复等待超时
    """

    def __init__(self, page, request_ctx, console: Console | None = None) -> None:
        self.page = page
        self.request = request_ctx
        self.console = console
        self.browser_download_failed = False
        self._probe_headers: dict[str, dict[str, str]] = {}
        self._peek_headers: dict[str, dict[str, str]] = {}
        self._peek_urls: dict[str, str] = {}
        self._body_headers: dict[str, str] | None = None
        self._body_url = ""
        self._body_validators: dict[str, str] = {}

    def probe(self, item: FileItem) -> tuple[str, int | None]:
        """探测文件名与大小：HEAD 优先，名字缺扩展名时才补读文件头。"""
        headers: dict[str, str] = {}
        try:
            resp = self.request.fetch(
                item.url,
                method="HEAD",
                headers={"Cache-Control": "no-cache"},
                timeout=PROBE_TIMEOUT_MS,
            )
            if 200 <= resp.status < 300:
                headers = _lower_headers(resp)
        except Exception as exc:
            if is_target_closed(exc):
                raise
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
        """读取文件头用于嗅探；服务端支持 Range 时只取几 KB，并记下 GET 侧响应头。"""
        try:
            resp = self.request.get(
                url, headers={"Range": f"bytes=0-{SNIFF_BYTES - 1}"}, timeout=PROBE_TIMEOUT_MS
            )
            if not 200 <= resp.status < 300:
                return b""
            self._peek_headers[url] = _lower_headers(resp)
            self._peek_urls[url] = str(getattr(resp, "url", "") or url)
            return resp.body()[:SNIFF_BYTES]
        except Exception as exc:
            if is_target_closed(exc):
                raise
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
        name, size = self.probe(item)
        cat_dir = category_dir(course_dir, item, name=name)
        natural = cat_dir / name
        head_headers = self._probe_headers.get(item.url, {})
        version_path = _version_path(course_dir, item.url)
        record = _read_version(version_path)
        if record is not None and not _is_within(record["path"], course_dir):
            record = None

        target = Path(record["path"]) if record is not None else natural
        target_exists = target.is_file()
        local_digest = _file_digest(target) if target_exists else None
        local_modified = False
        if record is not None and target_exists:
            local_modified = not _local_matches_record(target, record, local_digest)
            if _remote_state(record, head_headers, size) == "same":
                # 远端没变：本地没改就跳过，本地改过则保留本地修改
                return ("exists", _display_name(target, natural, course_dir))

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
            if self._looks_like_login_page(part, name, item.url, head_headers):
                raise NetworkError(f"下载返回了网页内容：{name}", "检查登录态后重试 bb-sync run")

            digest = _file_digest(part)
            validators = self._body_validators

            if record is not None and target_exists:
                if local_modified:
                    if digest == record["sha256"]:
                        # 远端其实没变（例如服务器没给版本标识）：保留本地修改
                        _write_version(version_path, target, written, digest, validators)
                        return ("exists", _display_name(target, natural, course_dir))
                    if digest == local_digest:
                        # 本地修改后的内容恰好与远端一致：接管为已核验版本
                        _write_version(version_path, target, written, digest, validators)
                        return ("exists", _display_name(target, natural, course_dir))
                    dest = self._save_conflict(part, natural, item.url, digest)
                    _write_version(version_path, dest, written, digest, validators)
                    _remember(index, dest.name, dest, written)
                    self._warn_conflict(item, target, dest)
                    return ("downloaded", dest.name)
                if digest == record["sha256"]:
                    # 内容与已核验版本一致：刷新版本记录即可
                    _write_version(version_path, target, written, digest, validators)
                    return ("exists", _display_name(target, natural, course_dir))
                self._replace(part, target, name)
                _write_version(version_path, target, written, digest, validators)
                _remember(index, target.name, target, written)
                return ("downloaded", target.name)

            if target_exists:
                # 没有版本记录的同名文件：内容一致才接管，不同则保留原文件另存远端版本
                if local_digest == digest:
                    _write_version(version_path, target, written, digest, validators)
                    return ("exists", _display_name(target, natural, course_dir))
                candidate = _index_match(index, name, written)
                if (
                    candidate is not None
                    and candidate != target
                    and candidate.is_file()
                    and _file_digest(candidate) == digest
                ):
                    _write_version(version_path, candidate, written, digest, validators)
                    _remember(index, name, candidate, written)
                    return ("exists", relative_path(candidate, course_dir))
                dest = self._save_conflict(part, natural, item.url, digest)
                _write_version(version_path, dest, written, digest, validators)
                _remember(index, dest.name, dest, written)
                self._warn_conflict(item, target, dest)
                return ("downloaded", dest.name)

            candidate = _index_match(index, name, written)
            if candidate is not None and candidate.is_file() and _file_digest(candidate) == digest:
                _write_version(version_path, candidate, written, digest, validators)
                _remember(index, name, candidate, written)
                return ("exists", relative_path(candidate, course_dir))
            self._replace(part, target, name)
            _write_version(version_path, target, written, digest, validators)
            _remember(index, target.name, target, written)
            return ("downloaded", target.name)
        finally:
            with contextlib.suppress(OSError):
                part.unlink()

    def _replace(self, part: Path, destination: Path, name: str) -> None:
        """原子替换目标文件；被阅读器占用时给出可重试的错误。"""
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(part, destination)
        except PermissionError as exc:
            raise NetworkError(
                f"无法替换文件：{name}",
                "关闭占用文件的阅读器并确认目录写入权限后重试 bb-sync run",
            ) from exc

    def _save_conflict(self, part: Path, target: Path, url: str, digest: str) -> Path:
        """把远端版本另存为独立文件名，原文件保持不变。"""
        base = _conflict_target(target, url)
        candidate = base
        counter = 2
        while candidate.exists():
            try:
                if candidate.is_file() and _file_digest(candidate) == digest:
                    break
            except OSError:
                pass
            candidate = base.with_name(f"{base.stem}-{counter}{base.suffix}")
            counter += 1
        self._replace(part, candidate, target.name)
        return candidate

    def _warn_conflict(self, item: FileItem, target: Path, dest: Path) -> None:
        if self.console is None:
            return
        self.console.warn(
            f"    [{item.category}] {target.name} 与远端内容不同，"
            f"远端版本另存为 {dest.name}（原文件保留）"
        )

    def _looks_like_login_page(
        self, part: Path, name: str, url: str, head_headers: dict[str, str]
    ) -> bool:
        with part.open("rb") as stream:
            head = stream.read(SNIFF_BYTES).lstrip().removeprefix(b"\xef\xbb\xbf").lstrip().lower()
        content_type = str(
            (self._body_headers or {}).get("content-type") or head_headers.get("content-type") or ""
        )
        return _looks_like_login_page(head, name, content_type, self._body_url or url)

    def _fetch_body(self, url: str, part: Path) -> bool:
        """取回文件体：优先浏览器原生下载，失败后本轮改用整块读取。"""
        self._body_headers = None
        self._body_url = ""
        self._body_validators = {}
        if not self.browser_download_failed:
            if self._try_browser_download(url, part):
                self._body_validators = self._resolve_browser_validators(url)
                return True
            self.browser_download_failed = True
        if self._try_buffered(url, part):
            self._body_validators = dict(self._body_headers or {})
            return True
        return False

    def _resolve_browser_validators(self, url: str) -> dict[str, str]:
        """浏览器下载拿不到响应头：尽量用 GET 侧响应头，确认不了再退回 HEAD。"""
        peek = self._peek_headers.get(url)
        if peek is not None:
            self._body_headers = peek
            self._body_url = self._body_url or self._peek_urls.get(url, url)
            return peek
        head = self._probe_headers.get(url, {})
        if not any(head.get(key) for key in _VERSION_KEYS):
            self._body_headers = head
            return {}
        confirmed = self._confirm_get_headers(url)
        if confirmed is not None:
            self._body_headers = confirmed
            return confirmed
        self._body_headers = head
        return head

    def _confirm_get_headers(self, url: str) -> dict[str, str] | None:
        """用一次 Range GET 确认 GET 侧版本标识（浏览器通道拿不到响应头）。"""
        try:
            resp = self.request.get(
                url,
                headers={"Range": "bytes=0-0", "Cache-Control": "no-cache"},
                timeout=PROBE_TIMEOUT_MS,
            )
        except Exception as exc:
            if is_target_closed(exc):
                raise
            return None
        if not 200 <= resp.status < 300:
            return None
        self._body_url = str(getattr(resp, "url", "") or url)
        return _lower_headers(resp)

    def _try_browser_download(self, url: str, part: Path) -> bool:
        """用页面里的 ``<a download>`` 触发浏览器下载，由 Chrome 流式写盘。"""
        try:
            with self.page.expect_download(timeout=DOWNLOAD_START_TIMEOUT_MS) as info:
                self.page.evaluate(_TRIGGER_DOWNLOAD_JS, url)
            download = info.value
            download.save_as(str(part))
            if download.failure() or not part.exists():
                raise OSError("浏览器下载未完成")
            self._body_url = str(getattr(download, "url", "") or url)
            return True
        except Exception as exc:
            with contextlib.suppress(OSError):
                part.unlink()
            if is_target_closed(exc):
                raise
            return False

    def _try_buffered(self, url: str, part: Path) -> bool:
        """兜底：用请求上下文整块读取后写盘；206 必须覆盖整个文件才接受。"""
        try:
            resp = self.request.get(
                url, headers={"Cache-Control": "no-cache"}, timeout=BUFFERED_TIMEOUT_MS
            )
            if not 200 <= resp.status < 300:
                return False
            headers = _lower_headers(resp)
            body = resp.body()
            if resp.status == 206:
                if not _partial_response_complete(headers, len(body)):
                    return False
            elif "content-encoding" not in headers:
                declared = _content_length(headers)
                if declared is not None and declared != len(body):
                    return False
            part.write_bytes(body)
            self._body_headers = headers
            self._body_url = str(getattr(resp, "url", "") or url)
        except Exception as exc:
            if is_target_closed(exc):
                raise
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
