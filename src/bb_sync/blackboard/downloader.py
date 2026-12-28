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

import asyncio
import contextlib
import gc
import hashlib
import inspect
import json
import mimetypes
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from bb_sync import paths
from bb_sync.blackboard.models import FileItem
from bb_sync.blackboard.scraper import sanitize_filename
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import NetworkError
from bb_sync.core.output import STYLE_MUTED, Console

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

#: 未完成下载的临时文件前缀与后缀；``build_index`` 会忽略 ``.part``，陈旧的
#: ``.bb-sync-*.part`` 会在下次非 dry-run 同步时自动清理
PART_PREFIX = ".bb-sync-"
PART_SUFFIX = ".part"

#: 认定为陈旧孤儿分片的最小修改间隔（秒，10 分钟；避开并发会话正在写入的分片）
STALE_PART_AGE_S = 600.0

#: 收到 KeyboardInterrupt 等 BaseException 时取消浏览器下载的短超时上限（秒）
_INTERRUPT_CANCEL_TIMEOUT_S = 1.5

#: 判断类型/去重所需的最少字节数（覆盖 ipynb 的 ``"cells"`` 探测窗口）
SNIFF_BYTES = 4096

#: HEAD 探测 / 嗅探文件头的超时（毫秒）
PROBE_TIMEOUT_MS = 30_000

#: 等待浏览器「开始下载」的超时（毫秒）；超时即认为浏览器通道不可用并熔断
DOWNLOAD_START_TIMEOUT_MS = 15_000

#: 浏览器下载连续无字节增长的停滞超时（毫秒）；只要仍在传输增长就放行大文件
DOWNLOAD_STALL_TIMEOUT_MS = 60_000

#: 单个大文件下载的总超时上限（毫秒），防止极低速或半开连接无限拖死
DOWNLOAD_MAX_TIMEOUT_MS = 600_000

#: 浏览器下载完成后的本地落盘复制超时基线（毫秒）
DOWNLOAD_SAVE_TIMEOUT_MS = 60_000

#: 取消/清理浏览器下载等控制操作的超时（毫秒）
DOWNLOAD_CONTROL_TIMEOUT_MS = 5_000

#: 兜底路线整块读取的基线超时（毫秒）
BUFFERED_TIMEOUT_MS = 60_000

#: 浏览器下载轮询完成状态与磁盘字节进度的间隔（秒）
_DOWNLOAD_POLL_INTERVAL_S = 0.5

#: 非 TTY 环境下单文件耗时超过该阈值后开始输出低噪音进度提示（秒）
DOWNLOAD_PROGRESS_DELAY_S = 5.0

#: 非 TTY 环境下慢速/大文件持续下载的进度提示间隔（秒）
DOWNLOAD_PROGRESS_INTERVAL_S = 15.0

#: 交互式 TTY 下超过该延迟才启动就地进度条，避免小文件闪烁（秒）
_TTY_PROGRESS_DELAY_S = 0.5

#: 交互式 TTY 下体积不小于该阈值的文件立即显示进度条（字节，2 MiB）
_TTY_IMMEDIATE_PROGRESS_BYTES = 2 * 1024 * 1024

#: 兜底整块读取对体积不小于该阈值的文件提前给出一次低噪音下载提示（字节，10 MiB）
LARGE_FILE_NOTICE_BYTES = 10 * 1024 * 1024

#: 按已知文件体积动态放宽兜底超时时假设的保守最低速率（256 KiB/s）
_BUFFERED_MIN_BYTES_PER_SEC = 256 * 1024

#: 浏览器下载通道成功过至少一次后，允许连续传输失败多少次才熔断
_BROWSER_CONSECUTIVE_FAIL_LIMIT = 2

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


def cleanup_stale_parts(
    course_dir: Path,
    *,
    max_age_s: float = STALE_PART_AGE_S,
    now: float | None = None,
) -> int:
    """清理课程目录下陈旧的 ``.bb-sync-*.part`` 孤儿分片，返回实际删除数。

    只清理同时满足 ``.bb-sync-`` 前缀、``.part`` 后缀且修改时间早于 ``max_age_s``
    的文件，绝不碰用户自己的 ``.part`` 文件或其他并发会话正在写入的新鲜分片；
    同时复用 :func:`_iter_pruned_paths` 跳过 ``.git`` / ``.venv`` 目录。
    """
    if not course_dir.exists() or _INDEX_IGNORED_DIRS.intersection(course_dir.parts):
        return 0
    current = time.time() if now is None else now
    removed = 0
    for path in _iter_pruned_paths(course_dir):
        if (
            not path.is_file()
            or not path.name.startswith(PART_PREFIX)
            or not path.name.endswith(PART_SUFFIX)
        ):
            continue
        try:
            age = current - path.stat().st_mtime
        except OSError:
            continue
        if age < max_age_s:
            continue
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed


def _unlink_part(part: Path) -> None:
    """删除临时 ``.part`` 文件；Windows 上若遇未回收句柄占用，先 ``gc.collect()`` 再重试一次。"""
    try:
        part.unlink(missing_ok=True)
    except PermissionError:
        gc.collect()
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
    except OSError:
        pass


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


def _format_size(num_bytes: int) -> str:
    """将字节数格式化为紧凑可读的体积（B / KB / MB / GB）。"""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def _buffered_timeout_ms(size: int | None) -> int:
    """按已知文件体积计算兜底整块读取超时：小文件保底 60s，大文件放宽至上限。"""
    if size is None or size <= 0:
        return BUFFERED_TIMEOUT_MS
    estimated_ms = int(size / _BUFFERED_MIN_BYTES_PER_SEC * 1000)
    return min(DOWNLOAD_MAX_TIMEOUT_MS, max(BUFFERED_TIMEOUT_MS, estimated_ms))


def _save_timeout_s(base_timeout_ms: int, size: int | None) -> float:
    """浏览器下载完成后的本地复制超时（秒），大文件按 2 MiB/s 放宽至 5 分钟。"""
    base_s = base_timeout_ms / 1000.0
    if size is None or size <= 0:
        return base_s
    return max(base_s, min(300.0, size / (2 * 1024 * 1024)))


def _dispose_response(resp: Any) -> None:
    """释放 Playwright APIResponse 在 Node 侧缓存的响应体，防止大文件堆积占满内存。"""
    dispose = getattr(resp, "dispose", None)
    if not callable(dispose):
        return
    try:
        dispose()
    except Exception as exc:
        if is_target_closed(exc):
            raise


def _artifact_path(download: Any) -> Path | None:
    """读取 Playwright Download 对应的本地临时落盘路径；不可用时返回 None。"""
    impl = getattr(download, "_impl_obj", None)
    artifact = getattr(impl, "_artifact", None)
    raw = getattr(artifact, "absolute_path", None)
    if isinstance(raw, (str, Path)) and str(raw):
        return Path(raw)
    return None


def _observed_download_bytes(artifact_path: Path | None, started_wall: float) -> int | None:
    """观察 Chrome 正在写入的临时下载文件字节数（支持 ``.crdownload`` 与最终文件）。"""
    if artifact_path is None:
        return None
    for candidate in (
        artifact_path,
        artifact_path.with_name(f"{artifact_path.name}.crdownload"),
    ):
        try:
            return candidate.stat().st_size
        except OSError:
            continue
    # 部分 Chromium 版本在确定最终文件名之前先写入 Unconfirmed *.crdownload
    parent = artifact_path.parent
    best_size: int | None = None
    best_mtime = started_wall - 2.0
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if not entry.name.endswith(".crdownload"):
                    continue
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                if stat.st_mtime >= best_mtime:
                    best_mtime = stat.st_mtime
                    best_size = stat.st_size
    except OSError:
        return None
    return best_size


def _is_async_download(download: Any) -> bool:
    """是否为携带 Playwright 内部事件循环协程接口的 Download 对象。"""
    sync_fn = getattr(download, "_sync", None)
    impl = getattr(download, "_impl_obj", None)
    return (
        callable(sync_fn)
        and impl is not None
        and inspect.iscoroutinefunction(getattr(impl, "failure", None))
        and inspect.iscoroutinefunction(getattr(impl, "save_as", None))
    )


async def _abort_download_impl(
    impl: Any,
    failure_task: asyncio.Task[str | None],
    control_timeout_s: float,
) -> None:
    """取消卡住的浏览器下载并回收等待任务，释放 Chrome 连接池槽位。"""
    cancel_fn: Any = getattr(impl, "cancel", None)
    if callable(cancel_fn):
        try:
            coro: Any = cancel_fn()
            await asyncio.wait_for(coro, timeout=control_timeout_s)
        except Exception as exc:
            if is_target_closed(exc):
                raise
    if not failure_task.done():
        done, _ = await asyncio.wait({failure_task}, timeout=min(2.0, control_timeout_s))
        if done:
            try:
                failure_task.result()
            except Exception as exc:
                if is_target_closed(exc):
                    raise
        else:
            failure_task.cancel()
            with contextlib.suppress(BaseException):
                await failure_task


async def _wait_and_save_download_impl(
    impl: Any,
    part: Path,
    *,
    artifact_path: Path | None,
    stall_timeout_s: float,
    max_timeout_s: float,
    save_timeout_s: float,
    control_timeout_s: float,
    poll_interval_s: float,
    on_tick: Callable[[int | None, float], None] | None = None,
) -> None:
    """在 Playwright 事件循环上带停滞/总超时保护地等待下载完成、落盘并清理临时副本。"""
    started_mono = time.monotonic()
    started_wall = time.time()
    last_progress_mono = started_mono
    last_bytes = 0
    failure_task: asyncio.Task[str | None] = asyncio.create_task(impl.failure())
    download_finished = False
    should_delete = False

    try:
        while True:
            done, _ = await asyncio.wait({failure_task}, timeout=poll_interval_s)
            if done:
                download_finished = True
                reason = failure_task.result()
                should_delete = True
                if reason:
                    raise OSError(f"浏览器下载失败：{reason}")
                break

            now = time.monotonic()
            observed = _observed_download_bytes(artifact_path, started_wall)
            if observed is not None and observed > last_bytes:
                last_bytes = observed
                last_progress_mono = now

            elapsed = now - started_mono
            stalled_for = now - last_progress_mono
            if on_tick is not None:
                reported = observed if observed is not None else (last_bytes or None)
                on_tick(reported, elapsed)

            if stalled_for >= stall_timeout_s:
                await _abort_download_impl(impl, failure_task, control_timeout_s)
                download_finished = True
                should_delete = True
                raise TimeoutError(f"浏览器下载停滞超时（{int(stall_timeout_s)}s 无进度）")
            if elapsed >= max_timeout_s:
                await _abort_download_impl(impl, failure_task, control_timeout_s)
                download_finished = True
                should_delete = True
                raise TimeoutError(f"浏览器下载超时（超过 {int(max_timeout_s)}s）")

        await asyncio.wait_for(impl.save_as(str(part)), timeout=save_timeout_s)
    except Exception as exc:
        if is_target_closed(exc):
            should_delete = False
        raise
    except BaseException:
        # KeyboardInterrupt 等中断：先短超时取消 Chrome 正在进行的下载，释放连接与 .crdownload 句柄
        should_delete = False
        if not download_finished:
            with contextlib.suppress(Exception):
                await _abort_download_impl(
                    impl,
                    failure_task,
                    min(_INTERRUPT_CANCEL_TIMEOUT_S, control_timeout_s),
                )
        raise
    finally:
        if not failure_task.done():
            failure_task.cancel()
            with contextlib.suppress(BaseException):
                await failure_task
        if should_delete:
            delete_fn: Any = getattr(impl, "delete", None)
            if callable(delete_fn):
                try:
                    coro: Any = delete_fn()
                    await asyncio.wait_for(coro, timeout=control_timeout_s)
                except Exception as exc:
                    if is_target_closed(exc):
                        raise


class DownloadSession:
    """一次同步复用的下载器（浏览器原生流式通道 + 整块读取兜底）。

    - ``probe`` 用 HEAD 拿文件名/大小与版本标识；名字缺扩展名时才补读文件头
    - 需要新下载时优先用浏览器原生下载，由 Chrome 直接流式写盘，并带停滞/总超时与进度显示
    - 浏览器下载启动失败或连续失败后熔断，本轮后续文件改走整块读取兜底
    """

    def __init__(
        self,
        page,
        request_ctx,
        console: Console | None = None,
        *,
        stall_timeout_ms: int = DOWNLOAD_STALL_TIMEOUT_MS,
        max_timeout_ms: int = DOWNLOAD_MAX_TIMEOUT_MS,
        save_timeout_ms: int = DOWNLOAD_SAVE_TIMEOUT_MS,
        control_timeout_ms: int = DOWNLOAD_CONTROL_TIMEOUT_MS,
        poll_interval_s: float = _DOWNLOAD_POLL_INTERVAL_S,
        progress_delay_s: float = DOWNLOAD_PROGRESS_DELAY_S,
        progress_interval_s: float = DOWNLOAD_PROGRESS_INTERVAL_S,
        tty_progress_delay_s: float = _TTY_PROGRESS_DELAY_S,
    ) -> None:
        self.page = page
        self.request = request_ctx
        self.console = console
        self.browser_download_failed = False
        self._browser_download_succeeded = False
        self._browser_consecutive_failures = 0
        self._last_browser_start_failed = False
        self._last_fetch_error: str | None = None
        self._stall_timeout_ms = stall_timeout_ms
        self._max_timeout_ms = max_timeout_ms
        self._save_timeout_ms = save_timeout_ms
        self._control_timeout_ms = control_timeout_ms
        self._poll_interval_s = poll_interval_s
        self._progress_delay_s = progress_delay_s
        self._progress_interval_s = progress_interval_s
        self._tty_progress_delay_s = tty_progress_delay_s
        self._probe_headers: dict[str, dict[str, str]] = {}
        self._peek_headers: dict[str, dict[str, str]] = {}
        self._peek_urls: dict[str, str] = {}
        self._body_headers: dict[str, str] | None = None
        self._body_url = ""
        self._body_validators: dict[str, str] = {}

    def probe(self, item: FileItem) -> tuple[str, int | None]:
        """探测文件名与大小：HEAD 优先，名字缺扩展名时才补读文件头。"""
        headers: dict[str, str] = {}
        resp = None
        target_closed = False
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
                target_closed = True
                raise
            headers = {}
        finally:
            if resp is not None and not target_closed:
                _dispose_response(resp)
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
        resp = None
        target_closed = False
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
                target_closed = True
                raise
            return b""
        finally:
            if resp is not None and not target_closed:
                _dispose_response(resp)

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
            prefix=PART_PREFIX, suffix=PART_SUFFIX, dir=target.parent
        )
        os.close(descriptor)
        part = Path(filename)
        try:
            if not self._fetch_body(
                item.url,
                part,
                category=item.category,
                name=name,
                expected_size=size,
            ):
                reason = f"（{self._last_fetch_error}）" if self._last_fetch_error else ""
                raise NetworkError(
                    f"下载失败：{name}{reason}", "检查网络或登录态后重试 bb-sync run"
                )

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
            _unlink_part(part)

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

    def _log_progress_line(
        self,
        category: str,
        name: str,
        *,
        received: int | None = None,
        total: int | None = None,
        elapsed: float | None = None,
    ) -> None:
        """非 TTY 环境下为慢速/大文件输出低噪音进度行（stderr，受 --quiet / --json 抑制）。"""
        if self.console is None or self.console.quiet or self.console.json_mode:
            return
        details: list[str] = []
        if received is not None and received > 0:
            if total is not None and total > 0:
                pct = min(99, int(received * 100 / total))
                details.append(f"{_format_size(received)} / {_format_size(total)}, {pct}%")
            else:
                details.append(_format_size(received))
        elif total is not None and total > 0:
            details.append(_format_size(total))
        if elapsed is not None and elapsed >= 1.0:
            details.append(f"已用 {int(elapsed)}s")
        suffix = f" ({', '.join(details)})" if details else ""
        badge = f"[{category}] " if category else ""
        label = name or "文件"
        self.console.line(
            ("    ... ", STYLE_MUTED),
            (badge, STYLE_MUTED),
            (f"正在下载 {label}{suffix}", STYLE_MUTED),
        )

    def _fetch_body(
        self,
        url: str,
        part: Path,
        *,
        category: str = "",
        name: str = "",
        expected_size: int | None = None,
    ) -> bool:
        """取回文件体：优先浏览器原生流式下载，失败后按策略熔断并回退整块读取。"""
        self._body_headers = None
        self._body_url = ""
        self._body_validators = {}
        self._last_fetch_error = None
        if not self.browser_download_failed:
            if self._try_browser_download(
                url, part, category=category, name=name, expected_size=expected_size
            ):
                self._browser_download_succeeded = True
                self._browser_consecutive_failures = 0
                self._body_validators = self._resolve_browser_validators(url)
                return True
            self._browser_consecutive_failures += 1
            if (
                self._last_browser_start_failed
                or not self._browser_download_succeeded
                or self._browser_consecutive_failures >= _BROWSER_CONSECUTIVE_FAIL_LIMIT
            ):
                self.browser_download_failed = True
        if self._try_buffered(url, part, category=category, name=name, expected_size=expected_size):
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
        if str(head.get("accept-ranges", "")).strip().lower() == "none":
            # 服务端声明不支持 Range，跳过探测 GET 以免把大文件重新下载一遍
            self._body_headers = head
            return head
        confirmed = self._confirm_get_headers(url)
        if confirmed is not None:
            self._body_headers = confirmed
            return confirmed
        self._body_headers = head
        return head

    def _confirm_get_headers(self, url: str) -> dict[str, str] | None:
        """用一次 Range GET 确认 GET 侧版本标识（浏览器通道拿不到响应头）。"""
        resp = None
        target_closed = False
        try:
            resp = self.request.get(
                url,
                headers={"Range": "bytes=0-0", "Cache-Control": "no-cache"},
                timeout=PROBE_TIMEOUT_MS,
            )
            if not 200 <= resp.status < 300:
                return None
            self._body_url = str(getattr(resp, "url", "") or url)
            return _lower_headers(resp)
        except Exception as exc:
            if is_target_closed(exc):
                target_closed = True
                raise
            return None
        finally:
            if resp is not None and not target_closed:
                _dispose_response(resp)

    def _try_browser_download(
        self,
        url: str,
        part: Path,
        *,
        category: str = "",
        name: str = "",
        expected_size: int | None = None,
    ) -> bool:
        """用页面里的 ``<a download>`` 触发浏览器下载，由 Chrome 流式写盘。"""
        self._last_browser_start_failed = True
        try:
            with self.page.expect_download(timeout=DOWNLOAD_START_TIMEOUT_MS) as info:
                self.page.evaluate(_TRIGGER_DOWNLOAD_JS, url)
            download = info.value
            self._last_browser_start_failed = False
            self._save_browser_download(
                download,
                part,
                category=category,
                name=name,
                expected_size=expected_size,
            )
            if not part.exists():
                raise OSError("浏览器下载未完成")
            self._body_url = str(getattr(download, "url", "") or url)
            return True
        except Exception as exc:
            _unlink_part(part)
            if is_target_closed(exc):
                raise
            if isinstance(exc, TimeoutError):
                self._last_fetch_error = str(exc) or "浏览器下载超时"
            return False

    def _save_browser_download(
        self,
        download: Any,
        part: Path,
        *,
        category: str = "",
        name: str = "",
        expected_size: int | None = None,
    ) -> None:
        """等待浏览器下载完成并保存到 ``.part``；真实 Playwright Download 带超时与进度。"""
        if not _is_async_download(download):
            download.save_as(str(part))
            if download.failure():
                raise OSError("浏览器下载未完成")
            delete_fn = getattr(download, "delete", None)
            if callable(delete_fn):
                with contextlib.suppress(Exception):
                    delete_fn()
            return

        label = f"[{category}] {name}" if category and name else (name or "文件")
        progress_cm = (
            self.console.download_progress(label, total=expected_size)
            if self.console is not None
            else contextlib.nullcontext(None)
        )
        with progress_cm as progress:
            use_tty_bar = progress is not None and progress.active
            if (
                use_tty_bar
                and progress is not None
                and expected_size is not None
                and expected_size >= _TTY_IMMEDIATE_PROGRESS_BYTES
            ):
                progress.show()

            next_log_elapsed = self._progress_delay_s

            def _on_tick(observed: int | None, elapsed: float) -> None:
                nonlocal next_log_elapsed
                if use_tty_bar and progress is not None:
                    if observed is not None and observed > 0:
                        progress.update(observed, total=expected_size)
                    elif elapsed >= self._tty_progress_delay_s:
                        progress.show()
                elif elapsed >= next_log_elapsed:
                    self._log_progress_line(
                        category,
                        name,
                        received=observed,
                        total=expected_size,
                        elapsed=elapsed,
                    )
                    next_log_elapsed = elapsed + self._progress_interval_s

            download._sync(
                _wait_and_save_download_impl(
                    download._impl_obj,
                    part,
                    artifact_path=_artifact_path(download),
                    stall_timeout_s=self._stall_timeout_ms / 1000.0,
                    max_timeout_s=self._max_timeout_ms / 1000.0,
                    save_timeout_s=_save_timeout_s(self._save_timeout_ms, expected_size),
                    control_timeout_s=self._control_timeout_ms / 1000.0,
                    poll_interval_s=self._poll_interval_s,
                    on_tick=_on_tick,
                )
            )

    def _try_buffered(
        self,
        url: str,
        part: Path,
        *,
        category: str = "",
        name: str = "",
        expected_size: int | None = None,
    ) -> bool:
        """兜底：用请求上下文整块读取后写盘；206 必须覆盖整个文件才接受。"""
        timeout_ms = _buffered_timeout_ms(expected_size)
        label = f"[{category}] {name}" if category and name else (name or "文件")
        is_large = expected_size is not None and expected_size >= LARGE_FILE_NOTICE_BYTES
        progress_cm = (
            self.console.download_progress(label, total=None)
            if self.console is not None and self.console.is_err_tty and is_large
            else contextlib.nullcontext(None)
        )
        resp = None
        target_closed = False
        try:
            with progress_cm as progress:
                if progress is not None and progress.active:
                    progress.show()
                elif is_large:
                    self._log_progress_line(category, name, total=expected_size)
                resp = self.request.get(
                    url, headers={"Cache-Control": "no-cache"}, timeout=timeout_ms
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
                target_closed = True
                raise
            if self._last_fetch_error is None and "timeout" in str(exc).lower():
                self._last_fetch_error = f"整块下载超时（{timeout_ms // 1000}s）"
            return False
        finally:
            if resp is not None and not target_closed:
                _dispose_response(resp)
        return True


__all__ = [
    "BUFFERED_TIMEOUT_MS",
    "DOWNLOAD_CONTROL_TIMEOUT_MS",
    "DOWNLOAD_MAX_TIMEOUT_MS",
    "DOWNLOAD_PROGRESS_DELAY_S",
    "DOWNLOAD_PROGRESS_INTERVAL_S",
    "DOWNLOAD_SAVE_TIMEOUT_MS",
    "DOWNLOAD_STALL_TIMEOUT_MS",
    "DOWNLOAD_START_TIMEOUT_MS",
    "DownloadSession",
    "HW_NUM",
    "LARGE_FILE_NOTICE_BYTES",
    "PART_PREFIX",
    "PART_SUFFIX",
    "PROBE_TIMEOUT_MS",
    "SIZE_DEDUP_THRESHOLD",
    "SNIFF_BYTES",
    "STALE_PART_AGE_S",
    "build_index",
    "category_dir",
    "cleanup_stale_parts",
    "relative_path",
    "sniff_ext",
]
