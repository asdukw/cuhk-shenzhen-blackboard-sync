"""本机浏览器后端：直接驱动用户已安装的 Chrome / Edge（分离进程 + CDP）。

设计要点：

- **不引入额外运行时**：浏览器就用用户机器上已有的 Chrome / Edge，本模块用
  ``--remote-debugging-port=0`` 把它拉起来，Playwright 只当 CDP 客户端。因此
  既不需要 Node / npm，也不需要 ``playwright install`` 下载浏览器。
- **分离进程**：浏览器独立于 CLI 进程存活——终端关掉、命令报错都不会把它带走，
  下一次运行直接复用同一个实例（登录态与冷启动时间都省下来）。要真正关掉它，
  用 :func:`stop_browser`（``bb-sync browser stop``）。
- **登录态持久化**：``--user-data-dir`` 指向 ``BB_SYNC_HOME/.browser-profile/<浏览器>``
  下的独立 profile，与用户日常使用的浏览器配置互不干扰。
- **端口自发现**：Chrome 会把实际监听的端口写进 profile 目录下的
  ``DevToolsActivePort``，所以「端口被占用」「并发运行」都不需要额外协调。

运行期文件（profile、运行状态、日志）统一放 ``BB_SYNC_HOME``（默认 ``~/.bb-sync``），
路径在模块导入时快照；需要换目录请通过 ``BB_SYNC_HOME`` 在启动前设置。

本模块不直接 ``print``：诊断一律走注入的 :class:`~bb_sync.core.output.Console`
（stderr），保证 ``bb-sync run --json`` 的 stdout 依然干净。
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import request

from bb_sync import paths
from bb_sync.core.errors import EnvironmentError_
from bb_sync.core.output import Console

IS_WIN = sys.platform.startswith("win")
IS_MACOS = sys.platform == "darwin"

PROFILE_ROOT = paths.BB_SYNC_HOME / ".browser-profile"
#: 当前实例的运行状态；``bb-sync browser status`` 与 doctor 都读它
STATE_FILE = PROFILE_ROOT / "session.json"
BROWSER_LOG = paths.BB_SYNC_HOME / "browser.log"

#: 会话租约目录（相对 ``PROFILE_ROOT``，运行期按当前快照解析）
LEASE_DIR_NAME = "leases"
CONTROL_LOCK_NAME = "control.lock"
LEASE_LOCK_SUFFIX = ".lock"
LEASE_META_SUFFIX = ".json"

#: 实例级控制锁的有界等待秒数：覆盖一次启动（60s）与关闭（10s）等待
CONTROL_LOCK_TIMEOUT = 90.0
_LOCK_POLL_INTERVAL = 0.05

#: 浏览器启动/关闭时轮询 DevTools 端口的间隔（原 250ms 偏保守）
_BROWSER_POLL_INTERVAL = 0.1

#: 同进程内已持有的锁路径（文件锁/跨线程测试都依赖它原子互斥）
_LOCK_REGISTRY = threading.Lock()
_HELD_LOCK_PATHS: set[str] = set()

#: 当前线程可重入持有控制锁的深度（key=(线程 ID, 路径)）
_CONTROL_DEPTH_GUARD = threading.Lock()
_CONTROL_LOCK_DEPTHS: dict[tuple[int, str], int] = {}

#: Chrome 自己写下的「DevTools 实际端口 + WebSocket 路径」文件名（我们只读不写）
PORT_FILE_NAME = "DevToolsActivePort"

#: 默认 console；命令层应传入自己的 console，模块级调用才保持静默
_SILENT = Console(quiet=True)

#: Chrome 一旦以 ``--remote-debugging-port`` 启动，``navigator.webdriver`` 就是 true
#: （实测：不经 Playwright、直接读 CDP 也是 true）。站点常用它判定「被自动化控制」，
#: 这里抹掉，与旧 Steel 后端的反检测能力保持对齐。
_STEALTH_JS = 'Object.defineProperty(navigator, "webdriver", {get: () => undefined});'


@dataclass(frozen=True)
class Browser:
    """一个可用的本机浏览器。"""

    name: str  # "chrome" / "edge"，同时用作 profile 子目录名
    path: Path

    @property
    def label(self) -> str:
        """给用户看的名字。"""
        return "Edge" if self.name == "edge" else "Chrome"

    @property
    def profile_dir(self) -> Path:
        """该浏览器的专用 profile 目录（登录态就存在这里）。"""
        return PROFILE_ROOT / self.name


@dataclass(frozen=True)
class Session:
    """一个正在运行的浏览器实例。"""

    browser: Browser
    port: int
    ws_url: str
    headed: bool

    @property
    def mode_label(self) -> str:
        """显示模式的中文说明。"""
        return "有窗口模式" if self.headed else "静默无窗口"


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


def browser_install_hint() -> str:
    """按平台给出浏览器安装方式。"""
    if IS_MACOS:
        return "macOS 可运行 brew install --cask google-chrome 或 microsoft-edge"
    if IS_WIN:
        return (
            "安装 Google Chrome 或使用 Windows 自带的 Edge；非默认位置时设置 CHROME_EXECUTABLE_PATH"
        )
    return "安装 Google Chrome、Chromium 或 Microsoft Edge；非默认位置时设置 CHROME_EXECUTABLE_PATH"


def _browser_candidates() -> tuple[tuple[str, str], ...]:
    """按当前平台列出 Chrome / Edge 的常见安装位置（Chrome 全部优先于 Edge）。"""
    if IS_WIN:
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),  # 用户级安装（无管理员权限时常见）
        ]
        rels = (
            ("chrome", r"Google\Chrome\Application\chrome.exe"),
            ("edge", r"Microsoft\Edge\Application\msedge.exe"),
        )
        return tuple((name, str(Path(root) / rel)) for name, rel in rels for root in roots if root)
    if IS_MACOS:
        apps = (Path("/Applications"), Path.home() / "Applications")
        mac_rels = (
            ("chrome", "Google Chrome.app/Contents/MacOS/Google Chrome"),
            ("edge", "Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        )
        return tuple((name, str(app / rel)) for name, rel in mac_rels for app in apps)
    return (
        ("chrome", "/usr/bin/google-chrome"),
        ("chrome", "/usr/bin/google-chrome-stable"),
        ("chrome", "/usr/bin/chromium"),
        ("chrome", "/usr/bin/chromium-browser"),
        ("edge", "/usr/bin/microsoft-edge"),
        ("edge", "/usr/bin/microsoft-edge-stable"),
    )


def _browser_name(path: Path) -> str:
    """从可执行文件名判断是哪家的浏览器（决定用哪个 profile 目录）。"""
    return "edge" if "edge" in path.name.lower() else "chrome"


def detect_browser(explicit: str | None = None) -> Browser | None:
    """探测可用的本机浏览器：显式指定 > ``CHROME_EXECUTABLE_PATH`` > 常见路径。

    显式指定（参数或环境变量）但文件不存在时直接报错，不静默回退到别的浏览器——
    否则用户会以为自己配的那份生效了。
    """
    override = explicit or os.environ.get("CHROME_EXECUTABLE_PATH")
    if override:
        candidate = Path(override).expanduser()
        if candidate.exists():
            return Browser(_browser_name(candidate), candidate)
        raise EnvironmentError_(
            f"指定的浏览器不存在：{candidate}",
            "检查 CHROME_EXECUTABLE_PATH 是否指向 chrome.exe / msedge.exe 的真实路径",
        )
    for name, raw in _browser_candidates():
        if Path(raw).exists():
            return Browser(name, Path(raw))
    return None


def _launch_args(browser: Browser, headed: bool) -> list[str]:
    """组装浏览器启动参数（纯函数，便于断言）。"""
    args = [
        str(browser.path),
        "--remote-debugging-port=0",  # 0 = 让 Chrome 自己挑空闲端口
        f"--user-data-dir={browser.profile_dir}",
    ]
    if not headed:
        args.append("--headless=new")
    args += [
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--window-size=1920,1080",
        "about:blank",
    ]
    return args


def _read_port_file(profile: Path) -> tuple[int, str] | None:
    """读 ``DevToolsActivePort``：首行是端口，次行是 WebSocket 路径。"""
    try:
        lines = (profile / PORT_FILE_NAME).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if len(lines) < 2:
        return None
    try:
        return int(lines[0].strip()), lines[1].strip()
    except ValueError:
        return None


# 本机回环必须绕过系统代理（用户环境常有 Clash 等），否则探测会被代理拒绝
_NO_PROXY_OPENER = request.build_opener(request.ProxyHandler({}))


def _probe(port: int, timeout: float = 2.0) -> dict | None:
    """访问 CDP 的 ``/json/version``；实例不在（端口关闭/非浏览器）则返回 None。"""
    try:
        with _NO_PROXY_OPENER.open(
            f"http://127.0.0.1:{port}/json/version", timeout=timeout
        ) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _read_state() -> dict[str, object]:
    """读运行状态；缺失或损坏时返回空字典。"""
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(session: Session, console: Console = _SILENT) -> None:
    """记录当前实例的运行状态（判断显示模式是否变化要用到它）。"""
    payload = {
        "tool": "bb-sync",
        "schema": 1,
        "browser": session.browser.name,
        "executable": str(session.browser.path),
        "profile": str(session.browser.profile_dir),
        "port": session.port,
        "headed": session.headed,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        console.warn(f"[browser] 写入运行状态失败（不影响使用）: {exc}")


def _clear_state() -> None:
    """删掉运行状态文件（实例已不存在时）。"""
    with contextlib.suppress(OSError):
        STATE_FILE.unlink(missing_ok=True)


def _lease_dir() -> Path:
    """租约目录：始终跟随当前 ``PROFILE_ROOT`` 快照。"""
    return PROFILE_ROOT / LEASE_DIR_NAME


def _lease_paths(session_id: str) -> tuple[Path, Path]:
    """返回一个会话的 ``(锁文件路径, 元数据文件路径)``。"""
    base = _lease_dir()
    return (
        base / f"{session_id}{LEASE_LOCK_SUFFIX}",
        base / f"{session_id}{LEASE_META_SUFFIX}",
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


class _FileLock:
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


def _control_lock_key() -> tuple[Path, str]:
    path = _lease_dir() / CONTROL_LOCK_NAME
    try:
        key = os.path.normcase(str(path.resolve()))
    except OSError:
        key = os.path.normcase(str(path))
    return path, key


@contextlib.contextmanager
def _control_lock(console: Console = _SILENT, *, timeout: float | None = None) -> Iterator[None]:
    """实例级短时控制锁：串行化租约扫描/清理、浏览器决策与租约登记。

    同一线程内允许重入一次（由外层 ``browser_session`` 持有期间调用公开
    ``ensure_browser`` / ``stop_browser`` 收尾）；其他线程/进程需等待释放。
    """
    del console  # 保留参数位以便将来诊断；当前只在超时时抛 EnvironmentError_
    path, key = _control_lock_key()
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
    lock = _FileLock(path)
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


def _write_lease_json(path: Path, record: LeaseRecord) -> None:
    """原子写入租约元数据（先写临时文件再替换，避免半截 JSON）。"""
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


def _read_lease_record(path: Path) -> LeaseRecord | None:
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
class _LeaseHandle:
    """本会话持有的租约：锁句柄 + 两个文件路径；退出时清理。"""

    session_id: str
    lock: _FileLock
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


def _register_lease(session: Session) -> _LeaseHandle:
    """在控制锁内登记本会话租约：先取得锁，再写入元数据。

    调用方必须已持有 ``_control_lock``。
    """
    lease_dir = _lease_dir()
    lease_dir.mkdir(parents=True, exist_ok=True)
    for _ in range(8):
        session_id = uuid.uuid4().hex
        lock_path, meta_path = _lease_paths(session_id)
        if lock_path.exists() or meta_path.exists():
            continue
        lock = _FileLock(lock_path)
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
            _write_lease_json(meta_path, record)
        except OSError as exc:
            lock.release()
            with contextlib.suppress(OSError):
                lock_path.unlink(missing_ok=True)
            raise EnvironmentError_(
                f"无法写入浏览器会话租约元数据：{meta_path}",
                f"检查 {lease_dir} 的写权限后重试；{exc}",
            ) from exc
        return _LeaseHandle(session_id, lock, lock_path, meta_path)
    raise EnvironmentError_(
        f"无法在租约目录登记浏览器会话：{lease_dir}",
        "检查目录权限与磁盘空间后重试；可清理残留的 .browser-profile/leases 文件",
    )


def _scan_active_leases(console: Console = _SILENT) -> list[ActiveLease]:
    """扫描租约目录：清理陈旧租约并返回活跃租约列表。

    调用方必须已持有 ``_control_lock``。
    """
    lease_dir = _lease_dir()
    if not lease_dir.is_dir():
        return []
    try:
        entries = list(lease_dir.iterdir())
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
        lock_path, meta_path = _lease_paths(session_id)
        if not lock_path.exists():
            if meta_path.exists():
                console.warn(f"[browser] 清理陈旧的会话租约元数据：{meta_path.name}")
                with contextlib.suppress(OSError):
                    meta_path.unlink(missing_ok=True)
            continue
        probe = _FileLock(lock_path)
        if probe.try_acquire():
            # 能取得锁 = 原持有进程已退出/崩溃，属于陈旧租约。
            probe.release()
            console.warn(f"[browser] 清理陈旧会话租约：{session_id}")
            with contextlib.suppress(OSError):
                meta_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                lock_path.unlink(missing_ok=True)
            continue
        record = _read_lease_record(meta_path)
        if record is None:
            console.warn(
                f"[browser] 活跃会话租约 {session_id} 的元数据缺失或损坏，保守视为仍在运行"
            )
        active.append(ActiveLease(session_id, record))
    return active


def current_session() -> Session | None:
    """当前正在运行的实例；没有在跑（或探测不到）则返回 None。

    以 Chrome 自己写的端口文件为准，因此即使 ``session.json`` 丢了也能发现实例；
    显示模式（有窗口 / 无窗口）只能从状态文件读，读不到就按无窗口处理。
    """
    try:
        browser = detect_browser()
    except EnvironmentError_:
        return None
    if browser is None:
        return None
    info = _read_port_file(browser.profile_dir)
    if info is None:
        return None
    port, ws_path = info
    if _probe(port) is None:
        return None
    return Session(
        browser, port, f"ws://127.0.0.1:{port}{ws_path}", bool(_read_state().get("headed"))
    )


def _launch(console: Console, browser: Browser, headed: bool, wait: float = 60.0) -> Session:
    """以分离进程启动浏览器，等 DevTools 端口就绪后返回会话。"""
    profile = browser.profile_dir
    profile.mkdir(parents=True, exist_ok=True)
    # 上次退出可能留下已失效的端口文件，先清掉，免得把死端口当成在跑的实例
    with contextlib.suppress(OSError):
        (profile / PORT_FILE_NAME).unlink(missing_ok=True)

    BROWSER_LOG.parent.mkdir(parents=True, exist_ok=True)
    # 日志句柄交给子进程即可，父进程关闭不影响子进程继续写
    with open(BROWSER_LOG, "a", encoding="utf-8") as logf:
        flags = 0
        if IS_WIN:
            # CREATE_NO_WINDOW：不加会闪出控制台窗口（DETACHED_PROCESS 下 Chrome 的
            # 子进程仍可能弹窗）；POSIX 类型存根里没有这个常量，用 getattr 兜底
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        # 分离：Windows 靠 CREATE_* 标志，POSIX 靠独立会话，
        # 这样关掉终端、命令退出都不会把浏览器一起带走
        subprocess.Popen(
            _launch_args(browser, headed),
            stdout=logf,
            stderr=logf,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
            start_new_session=not IS_WIN,
        )

    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        info = _read_port_file(profile)
        if info is not None and _probe(info[0]) is not None:
            port, ws_path = info
            session = Session(browser, port, f"ws://127.0.0.1:{port}{ws_path}", headed)
            _write_state(session, console)
            return session
        time.sleep(_BROWSER_POLL_INTERVAL)
    raise EnvironmentError_(
        f"{browser.label} 启动超时（{wait:.0f} 秒）",
        f"查看日志 {BROWSER_LOG}；若浏览器被安全软件或组策略拦截，"
        f"可先手动打开一次 {browser.path} 再重试",
    )


def _ensure_browser_locked(console: Console, headed: bool) -> Session:
    """在已持有控制锁时决定复用、重启或启动浏览器。"""
    browser = detect_browser()
    if browser is None:
        raise EnvironmentError_("未检测到 Chrome 或 Edge", browser_install_hint())

    # 先扫描并清理陈旧租约，使后续冲突判断只面对真正活跃的会话。
    active = _scan_active_leases(console)
    live = current_session()
    if live is not None:
        if live.browser.path == browser.path and live.headed == headed:
            console.log(
                f"[browser] 复用已在运行的 {browser.label}（{live.mode_label}，端口 {live.port}）"
            )
            _write_state(live, console)
            return live
        if active:
            target_mode = "有窗口模式" if headed else "静默无窗口"
            raise EnvironmentError_(
                f"已有其他 bb-sync 会话正在使用浏览器，无法从 {live.mode_label} 切换到{target_mode}",
                "请等待其他会话结束或稍后重试；运行中的共享浏览器不会被强行重启（不要手动关闭窗口）",
            )
        console.step(f"[browser] 运行方式已变化，重启 {live.browser.label} ...")
        stop_browser(console)

    console.step(f"[browser] 启动 {browser.label}（{browser.profile_dir}）...")
    session = _launch(console, browser, headed)
    console.success(f"[browser] {browser.label} 就绪（{session.mode_label}，端口 {session.port}）")
    return session


def ensure_browser(console: Console = _SILENT, headed: bool = False) -> Session:
    """确保有一个可用的浏览器实例并返回它（已经在跑就复用）。

    复用是「分离进程」的收益：省掉冷启动，也让登录态的浏览器会话连续。
    但同一个 profile 不能同时开两个实例——参数不一致时后启动的进程只会把命令转发给
    旧实例然后自己退出，所以显示模式或浏览器变化时必须先关掉旧的；若已有其他活跃
    会话占用共享浏览器，则拒绝重启（退出码 7）而不打断对方。
    """
    with _control_lock(console):
        return _ensure_browser_locked(console, headed)


@contextlib.contextmanager
def browser_session(
    console: Console = _SILENT, *, headed: bool = False, keep_open: bool = False
) -> Iterator[Session]:
    """借一个浏览器来跑一次命令，并在结束时按约定收尾。

    默认**跑完就关**——命令结束（成功或失败）都不留后台进程，用户机器上不会
    莫名其妙多出一个浏览器在跑。``keep_open=True`` 只保留浏览器实例（不保留
    活跃租约），用于手动过 MFA、连续多次运行或调试；之后用 :func:`stop_browser`
    （``bb-sync browser stop``）关闭。

    无论哪种模式，浏览器进程本身都是分离的：命令中途终端被关掉，它也不会被带走。
    """
    with _control_lock(console):
        session = ensure_browser(console, headed)
        lease = _register_lease(session)
    try:
        yield session
    finally:
        with _control_lock(console):
            lease.release()
            others = _scan_active_leases(console)
            if keep_open:
                console.log("[browser] 已保留后台浏览器（--keep-open）；关闭：bb-sync browser stop")
            elif others:
                console.log("[browser] 仍有其他活跃会话，保留后台浏览器（最后一方退出时自动关闭）")
            else:
                stop_browser(console)


def _stop_browser_locked(console: Console) -> bool:
    """在已持有控制锁时通过 CDP ``Browser.close`` 关闭浏览器。"""
    session = current_session()
    if session is None:
        _clear_state()
        return False

    from playwright.sync_api import sync_playwright  # 延迟导入，保住 --help 冷启动

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(session.ws_url, timeout=20000)
            browser.new_browser_cdp_session().send("Browser.close")
    except Exception as exc:
        console.warn(f"[browser] 关闭浏览器失败: {exc}")
        return False

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _probe(session.port, timeout=1.0) is not None:
        time.sleep(_BROWSER_POLL_INTERVAL)
    with contextlib.suppress(OSError):
        (session.browser.profile_dir / PORT_FILE_NAME).unlink(missing_ok=True)
    _clear_state()
    console.log("[browser] 已关闭后台浏览器（登录态保留在 profile）")
    return True


def stop_browser(console: Console = _SILENT) -> bool:
    """关闭后台浏览器实例（登录态保留在 profile）；没在跑则返回 False。

    走 CDP 的 ``Browser.close``，让 Chrome 自己正常退出并把 profile 落盘。
    不按 PID 杀进程：状态文件里的 PID 可能已被系统回收，误杀无关进程的代价太大。
    """
    with _control_lock(console):
        return _stop_browser_locked(console)


@contextlib.contextmanager
def connect(p: Any, session: Session) -> Iterator[tuple[Any, Any, Any]]:
    """通过 CDP 接入分离的浏览器，上下文内 yield ``(browser, context, page)``。

    每次进入都通过 ``ctx.new_page()`` 创建本会话独占的新标签页，退出时只关闭自己
    创建的页面（不关闭其他会话的标签页，也不关闭整个浏览器）。调用方必须在
    ``with sync_playwright() as p:`` 代码块内部使用本上下文管理器，这样页面清理
    会发生在 Playwright 退出之前。

    调用方**不要**用 ``browser.close()`` 收尾：对 ``connect_over_cdp`` 得到的
    browser 它只断开 CDP 连接，不会结束进程（实测）。要真关掉实例请用
    :func:`stop_browser`；正常跑完直接退出即可，浏览器按设计继续活着。
    """
    # Playwright 也会读取系统代理，回环地址需要显式豁免
    os.environ["NO_PROXY"] = "127.0.0.1,localhost,*"
    os.environ["no_proxy"] = "127.0.0.1,localhost,*"
    browser = p.chromium.connect_over_cdp(session.ws_url, timeout=60000)
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    ctx.add_init_script(_STEALTH_JS)
    page = ctx.new_page()
    try:
        yield browser, ctx, page
    finally:
        with contextlib.suppress(Exception):
            page.close()


__all__ = [
    "BROWSER_LOG",
    "Browser",
    "CONTROL_LOCK_TIMEOUT",
    "LEASE_DIR_NAME",
    "PROFILE_ROOT",
    "STATE_FILE",
    "ActiveLease",
    "LeaseRecord",
    "Session",
    "browser_install_hint",
    "browser_session",
    "connect",
    "current_session",
    "detect_browser",
    "ensure_browser",
    "stop_browser",
]
