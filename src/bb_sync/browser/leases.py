"""跨平台独占文件锁与浏览器多进程会话租约。

多进程并发访问同一个隔离浏览器 profile 时，由本模块维护 ``leases/`` 目录下的
短时控制锁与会话租约：

- 每个活跃会话持有两个分离文件：``<session_id>.lock`` 只写 1 字节占位符并持 OS
  独占锁（Windows ``msvcrt.locking`` / POSIX ``fcntl.flock``），``<session_id>.json``
  保存元数据（PID、浏览器、端口、显示模式、启动时间）。锁与元数据分离是因为
  Windows 强制字节锁会阻止其他进程读取被锁区域；
- 短时控制锁 ``control.lock`` 串行化「清理陈旧租约 → 决定复用/重启 → 登记新租约」；
- 进程崩溃时操作系统内核自动释放文件锁，后续扫描即可识别为陈旧租约并清理。

本模块不导入 Playwright，保证冷启动路径零重依赖。
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bb_sync.core.errors import EnvironmentError_
from bb_sync.core.output import Console

IS_WIN = sys.platform.startswith("win")

#: 会话租约目录名与文件名约定
LEASE_DIR_NAME = "leases"
CONTROL_LOCK_NAME = "control.lock"
LEASE_LOCK_SUFFIX = ".lock"
LEASE_META_SUFFIX = ".json"

#: 实例级控制锁的有界等待秒数：覆盖一次启动（60s）与关闭（10s）等待
CONTROL_LOCK_TIMEOUT = 90.0
_LOCK_POLL_INTERVAL = 0.05

#: 同进程内已持有的锁路径（文件锁/跨线程测试都依赖它原子互斥）
_LOCK_REGISTRY = threading.Lock()
_HELD_LOCK_PATHS: set[str] = set()

#: 当前线程可重入持有控制锁的深度（key=(线程 ID, 路径)）
_CONTROL_DEPTH_GUARD = threading.Lock()
_CONTROL_LOCK_DEPTHS: dict[tuple[int, str], int] = {}

#: 默认静默 console；命令层应注入自己的 console
_SILENT = Console(quiet=True)


@dataclass(frozen=True)
class LeaseRecord:
    """一个活跃会话的租约元数据（落在 ``<session_id>.json``）。"""

    session_id: str
    pid: int
    browser: str
    executable: str
    port: int
    headed: bool
    started_at: str


@dataclass(frozen=True)
class ActiveLease:
    """扫描到的活跃租约；元数据缺失/损坏时 ``record`` 为 None（保守视为活跃）。"""

    session_id: str
    record: LeaseRecord | None


def lease_dir(profile_root: Path) -> Path:
    """返回指定 profile 根目录对应的租约目录。"""
    return profile_root / LEASE_DIR_NAME


def lease_paths(directory: Path, session_id: str) -> tuple[Path, Path]:
    """返回一个会话的 ``(锁文件路径, 元数据文件路径)``。"""
    return (
        directory / f"{session_id}{LEASE_LOCK_SUFFIX}",
        directory / f"{session_id}{LEASE_META_SUFFIX}",
    )


def _try_os_lock(fh: Any) -> bool:
    """尝试对锁文件第 0 字节加非阻塞独占锁；已被占用返回 False。"""
    if IS_WIN:
        msvcrt = importlib.import_module("msvcrt")
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    fcntl = importlib.import_module("fcntl")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_os(fh: Any) -> None:
    """释放第 0 字节上的独占锁（忽略已失效/不支持错误）。"""
    if IS_WIN:
        msvcrt = importlib.import_module("msvcrt")
        with contextlib.suppress(OSError):
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        return
    fcntl = importlib.import_module("fcntl")
    with contextlib.suppress(OSError):
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class FileLock:
    """跨平台独占文件锁。

    Windows ``msvcrt.locking`` 是强制字节锁，所以锁文件只放一个占位字节，
    绝不向其中写 JSON 元数据；其他进程读取独立的 ``<session_id>.json`` 不受影响。
    同进程内用 ``_HELD_LOCK_PATHS`` 记录持有状态，使跨线程与单测也能可靠互斥。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Any | None = None
        self._key: str | None = None

    def _path_key(self) -> str:
        try:
            return os.path.normcase(str(self.path.resolve()))
        except OSError:
            return os.path.normcase(str(self.path))

    def try_acquire(self) -> bool:
        """非阻塞尝试加锁；成功返回 True，已被占用或无法打开返回 False。"""
        key = self._path_key()
        with _LOCK_REGISTRY:
            if key in _HELD_LOCK_PATHS:
                return False
            _HELD_LOCK_PATHS.add(key)
        fh = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = self.path.open("a+b")
            # Windows 字节锁要求区域内至少存在一个字节；新文件先写占位字节。
            if os.fstat(fh.fileno()).st_size == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if not _try_os_lock(fh):
                fh.close()
                with _LOCK_REGISTRY:
                    _HELD_LOCK_PATHS.discard(key)
                return False
        except OSError:
            if fh is not None:
                with contextlib.suppress(OSError):
                    fh.close()
            with _LOCK_REGISTRY:
                _HELD_LOCK_PATHS.discard(key)
            return False
        self._fh = fh
        self._key = key
        return True

    def acquire(self, timeout: float) -> bool:
        """在 ``timeout`` 秒内重试获取独占锁。"""
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            if self.try_acquire():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(_LOCK_POLL_INTERVAL, remaining))

    def release(self) -> None:
        """解锁、关闭句柄并释放进程内登记（幂等）。"""
        fh = self._fh
        key = self._key
        self._fh = None
        self._key = None
        try:
            if fh is not None:
                _unlock_os(fh)
                with contextlib.suppress(OSError):
                    fh.close()
        finally:
            if key is not None:
                with _LOCK_REGISTRY:
                    _HELD_LOCK_PATHS.discard(key)


def _control_lock_key(directory: Path) -> tuple[Path, str]:
    path = directory / CONTROL_LOCK_NAME
    try:
        key = os.path.normcase(str(path.resolve()))
    except OSError:
        key = os.path.normcase(str(path))
    return path, key


@contextlib.contextmanager
def control_lock(
    directory: Path, console: Console = _SILENT, *, timeout: float | None = None
) -> Iterator[None]:
    """实例级短时控制锁：串行化租约扫描/清理、浏览器决策与租约登记。

    同一线程内允许重入（由外层 ``browser_session`` 持有期间调用公开
    ``ensure_browser`` / ``stop_browser`` 收尾）；其他线程/进程需等待释放。
    """
    del console  # 保留参数位以便将来诊断；当前只在超时时抛 EnvironmentError_
    path, key = _control_lock_key(directory)
    owner = (threading.get_ident(), key)
    with _CONTROL_DEPTH_GUARD:
        depth = _CONTROL_LOCK_DEPTHS.get(owner, 0)
    if depth > 0:
        with _CONTROL_DEPTH_GUARD:
            _CONTROL_LOCK_DEPTHS[owner] = depth + 1
        try:
            yield
        finally:
            with _CONTROL_DEPTH_GUARD:
                left = _CONTROL_LOCK_DEPTHS.get(owner, 1) - 1
                if left > 0:
                    _CONTROL_LOCK_DEPTHS[owner] = left
                else:
                    _CONTROL_LOCK_DEPTHS.pop(owner, None)
        return

    wait = CONTROL_LOCK_TIMEOUT if timeout is None else timeout
    lock = FileLock(path)
    if not lock.acquire(timeout=wait):
        raise EnvironmentError_(
            f"等待浏览器会话控制锁超时：{path}",
            "另一个 bb-sync 命令可能正在启动或切换浏览器；请等待其结束或稍后重试",
        )
    with _CONTROL_DEPTH_GUARD:
        _CONTROL_LOCK_DEPTHS[owner] = 1
    try:
        yield
    finally:
        with _CONTROL_DEPTH_GUARD:
            _CONTROL_LOCK_DEPTHS.pop(owner, None)
        lock.release()


def write_lease_json(path: Path, record: LeaseRecord) -> None:
    """原子写入租约元数据（先写临时文件再 ``os.replace``，避免半截 JSON）。"""
    payload = {
        "session_id": record.session_id,
        "pid": record.pid,
        "browser": record.browser,
        "executable": record.executable,
        "port": record.port,
        "headed": record.headed,
        "started_at": record.started_at,
    }
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def read_lease_record(path: Path) -> LeaseRecord | None:
    """读租约元数据；文件缺失、损坏或字段不全时返回 None。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return LeaseRecord(
            session_id=str(data["session_id"]),
            pid=int(data["pid"]),
            browser=str(data["browser"]),
            executable=str(data["executable"]),
            port=int(data["port"]),
            headed=bool(data["headed"]),
            started_at=str(data["started_at"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


@dataclass
class LeaseHandle:
    """本会话持有的租约：锁句柄 + 两个文件路径；退出时清理。"""

    session_id: str
    lock: FileLock
    lock_path: Path
    meta_path: Path
    released: bool = False

    def release(self) -> None:
        """删除元数据、释放锁、删除锁文件（幂等）。"""
        if self.released:
            return
        self.released = True
        with contextlib.suppress(OSError):
            self.meta_path.unlink(missing_ok=True)
        self.lock.release()
        with contextlib.suppress(OSError):
            self.lock_path.unlink(missing_ok=True)


def register_lease(
    directory: Path,
    session: Any,
    *,
    write_json: Callable[[Path, LeaseRecord], None] | None = None,
) -> LeaseHandle:
    """在控制锁内登记本会话租约：先取得锁，再写入元数据。

    调用方必须已持有 :func:`control_lock`。
    """
    writer = write_lease_json if write_json is None else write_json
    directory.mkdir(parents=True, exist_ok=True)
    for _ in range(8):
        session_id = uuid.uuid4().hex
        lock_path, meta_path = lease_paths(directory, session_id)
        if lock_path.exists() or meta_path.exists():
            continue
        lock = FileLock(lock_path)
        if not lock.try_acquire():
            continue
        browser_obj = getattr(session, "browser", None)
        port_raw = getattr(session, "port", 0)
        record = LeaseRecord(
            session_id=session_id,
            pid=os.getpid(),
            browser=str(getattr(browser_obj, "name", "unknown")),
            executable=str(getattr(browser_obj, "path", "")),
            port=port_raw if isinstance(port_raw, int) else 0,
            headed=bool(getattr(session, "headed", False)),
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        )
        try:
            writer(meta_path, record)
        except OSError as exc:
            lock.release()
            with contextlib.suppress(OSError):
                lock_path.unlink(missing_ok=True)
            raise EnvironmentError_(
                f"无法写入浏览器会话租约元数据：{meta_path}",
                f"检查 {directory} 的写权限后重试；{exc}",
            ) from exc
        return LeaseHandle(session_id, lock, lock_path, meta_path)
    raise EnvironmentError_(
        f"无法在租约目录登记浏览器会话：{directory}",
        "检查目录权限与磁盘空间后重试；可清理残留的 .browser-profile/leases 文件",
    )


def scan_active_leases(directory: Path, console: Console = _SILENT) -> list[ActiveLease]:
    """扫描租约目录：清理陈旧租约并返回活跃租约列表。

    调用方必须已持有 :func:`control_lock`。
    """
    if not directory.is_dir():
        return []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    stems: set[str] = set()
    for entry in entries:
        if not entry.is_file() or entry.name == CONTROL_LOCK_NAME:
            continue
        if entry.name.endswith(LEASE_LOCK_SUFFIX):
            stems.add(entry.name[: -len(LEASE_LOCK_SUFFIX)])
        elif entry.name.endswith(LEASE_META_SUFFIX):
            stems.add(entry.name[: -len(LEASE_META_SUFFIX)])

    active: list[ActiveLease] = []
    for session_id in sorted(stems):
        lock_path, meta_path = lease_paths(directory, session_id)
        if not lock_path.exists():
            if meta_path.exists():
                console.warn(f"[browser] 清理陈旧的会话租约元数据：{meta_path.name}")
                with contextlib.suppress(OSError):
                    meta_path.unlink(missing_ok=True)
            continue
        probe = FileLock(lock_path)
        if probe.try_acquire():
            # 能取得锁 = 原持有进程已退出/崩溃，属于陈旧租约。
            probe.release()
            console.warn(f"[browser] 清理陈旧会话租约：{session_id}")
            with contextlib.suppress(OSError):
                meta_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                lock_path.unlink(missing_ok=True)
            continue
        record = read_lease_record(meta_path)
        if record is None:
            console.warn(
                f"[browser] 活跃会话租约 {session_id} 的元数据缺失或损坏，保守视为仍在运行"
            )
        active.append(ActiveLease(session_id, record))
    return active


__all__ = [
    "ActiveLease",
    "CONTROL_LOCK_NAME",
    "CONTROL_LOCK_TIMEOUT",
    "FileLock",
    "LEASE_DIR_NAME",
    "LEASE_LOCK_SUFFIX",
    "LEASE_META_SUFFIX",
    "LeaseHandle",
    "LeaseRecord",
    "control_lock",
    "lease_dir",
    "lease_paths",
    "read_lease_record",
    "register_lease",
    "scan_active_leases",
    "write_lease_json",
]
