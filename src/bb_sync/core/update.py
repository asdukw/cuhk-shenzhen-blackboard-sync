"""检查 bb-sync 是否有新版本，并在落后时提示用户升级（对齐 gh 风格）。

更新检查属于「锦上添花」的非关键路径，必须满足四条约束：

- **绝不阻塞/破坏主命令**：缓存缺失或过期时只在后台 daemon 线程里以短超时
  异步刷新，主命令结束时最多等极短窗口（见 ``MAX_NOTIFY_WAIT_SECONDS``）；
  网络、缓存或 GitHub API 异常一律静默忽略，不影响退出码；
- **不频繁访问网络**：结果（含失败）原子写入 ``BB_SYNC_HOME/update-check.json``
  （临时文件 + ``os.replace``），默认 24 小时内不重复检查；
- **严格静默**：stderr 非交互式 TTY、``--json`` / ``--quiet``、帮助 / 版本 /
  补全、常见 CI 环境变量或禁用开关生效时，不提示也不发起检查；
- **不污染 stdout**：提示只在命令成功结束后写 stderr，且给出简洁的
  ``当前版本 → 最新版本``、可复制的一行升级命令与 Release 链接。

本模块只依赖标准库与 :mod:`bb_sync` 的版本 / 路径信息，不在顶层导入
``rich`` / ``playwright`` / ``pydantic`` / ``keyring``，避免拖慢冷启动。
"""

from __future__ import annotations

import contextlib
import importlib.metadata as metadata
import json
import os
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib import error, request

from bb_sync import __version__, paths

if TYPE_CHECKING:  # 仅用于类型标注，运行时由 Console 自己惰性导入 rich
    from bb_sync.core.output import Console

#: GitHub 最新 release API。仓库是 bb-sync 的唯一发布入口。
RELEASES_API = "https://api.github.com/repos/asdukw/cuhk-shenzhen-blackboard-sync/releases/latest"

#: 更新检查缓存文件（放在用户运行时目录，不写当前工作目录）。
CACHE_NAME = "update-check.json"

#: 同一版本检查结果的缓存时长：一天最多访问一次 GitHub。
CACHE_TTL_SECONDS = 24 * 60 * 60

#: 单次 HTTP 请求超时；更新检查在后台线程运行，不应明显拖慢 CLI 退出。
REQUEST_TIMEOUT_SECONDS = 2.0

#: 主命令结束读取后台结果时允许等待的极短窗口；慢网络时直接留给下次运行。
MAX_NOTIFY_WAIT_SECONDS = 0.05

#: 设置任一环境变量为非空值时关闭自动更新检查（保留旧名并兼容通用开关）。
DISABLE_ENV = "BB_SYNC_NO_UPDATE_CHECK"
DISABLE_ENVS = (DISABLE_ENV, "BB_SYNC_NO_UPDATE_NOTIFIER", "NO_UPDATE_NOTIFIER")

#: 常见 CI 环境变量；真值非空时自动静默，不发起更新检查。
CI_ENV_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "CIRCLECI",
    "BUILDKITE",
    "JENKINS_URL",
    "TF_BUILD",
    "TRAVIS",
    "APPVEYOR",
    "CODEBUILD_BUILD_ID",
    "TEAMCITY_VERSION",
    "DRONE",
    "BITBUCKET_BUILD_NUMBER",
)

_VERSION_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)")
_SOURCE_DEV_VERSION = "0.0.0.dev0"
_FALSEY_ENV_VALUES = frozenset({"0", "false", "no", "off"})

#: 不同安装方式对应的一行升级命令。
UPGRADE_COMMANDS: dict[str, str] = {
    "uv_tool": "uv tool upgrade bb-sync",
    "pip": "python -m pip install --upgrade bb-sync",
    "pipx": "pipx upgrade bb-sync",
    "editable": "git pull && uv sync",
}


@dataclass(frozen=True)
class ReleaseInfo:
    """GitHub 最新 release 的规范化信息。"""

    version: str
    tag: str
    url: str


@dataclass(frozen=True)
class UpdateInfo:
    """调用方需要展示的「当前版本 → 最新版本」信息。"""

    current: str
    latest: str
    release_url: str


@dataclass
class UpdateCheckHandle:
    """一次后台更新检查的句柄，供命令分发与结束阶段共享。"""

    done: threading.Event = field(default_factory=threading.Event)
    release: ReleaseInfo | None = None
    stale_release: ReleaseInfo | None = None
    thread: threading.Thread | None = None


def _version_key(value: str) -> tuple[int, ...] | None:
    """把 ``v1.2.3`` 这类版本号转成可比较的数字元组。

    只支持本项目使用的语义化数字版本；遇到无法识别的字符串时返回 ``None``，
    让调用方安静跳过，而不是猜一个可能错误的比较结果。
    """
    match = _VERSION_RE.match(value.strip())
    if match is None:
        return None
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:  # pragma: no cover - 正则已限制为数字与点
        return None


def is_outdated(current: str, latest: str) -> bool:
    """判断 ``current`` 是否严格落后于 ``latest``。"""
    current_key = _version_key(current)
    latest_key = _version_key(latest)
    if current_key is None or latest_key is None:
        return False

    width = max(len(current_key), len(latest_key))
    current_padded = current_key + (0,) * (width - len(current_key))
    latest_padded = latest_key + (0,) * (width - len(latest_key))
    return current_padded < latest_padded


def _normalize_version(value: str) -> str | None:
    """去掉版本号开头的 ``v``，并校验其格式。"""
    normalized = value.strip()
    if normalized[:1] in {"v", "V"}:
        normalized = normalized[1:]
    return normalized if _version_key(normalized) is not None else None


def _release_url(version: str, tag: str | None = None) -> str:
    """GitHub release 页面地址；API 没给 html_url 时兜底生成。"""
    return f"https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/releases/tag/{tag or f'v{version}'}"


def _env_set(name: str) -> bool:
    """环境变量是否被设置为非空值（禁用开关语义）。"""
    value = os.environ.get(name)
    return bool(value and value.strip())


def _env_truthy(name: str) -> bool:
    """环境变量是否为真值；显式 ``0/false/no/off`` 视为未启用。"""
    value = os.environ.get(name)
    if value is None:
        return False
    normalized = value.strip().lower()
    return bool(normalized) and normalized not in _FALSEY_ENV_VALUES


def _disabled() -> bool:
    """是否通过环境变量关闭更新检查（含兼容别名与通用开关）。"""
    return any(_env_set(name) for name in DISABLE_ENVS)


def _in_ci() -> bool:
    """当前是否处于常见 CI 环境。"""
    return any(_env_truthy(name) for name in CI_ENV_VARS)


def _in_completion() -> bool:
    """当前是否在 shell 补全脚本里运行。"""
    if _env_set("_BB_SYNC_COMPLETE"):
        return True
    return any(_env_set(name) for name in ("COMP_LINE", "COMP_POINT", "COMP_WORDS"))


def _stderr_is_tty() -> bool:
    """stderr 是否为交互式终端；异常时按非 TTY 处理。"""
    try:
        return bool(sys.stderr.isatty())
    except Exception:
        return False


def _suppressed(*, json_mode: bool = False, quiet: bool = False) -> bool:
    """是否需要完全跳过更新检查与提示。"""
    if json_mode or quiet:
        return True
    if _disabled() or _in_ci() or _in_completion():
        return True
    return not _stderr_is_tty()


def _distribution() -> Any:
    """读取当前 bb-sync 的安装元数据；任何异常都视为不可检测。"""
    try:
        return metadata.distribution("bb-sync")
    except Exception:
        return None


def _is_editable_distribution(dist: Any) -> bool:
    """根据 PEP 610 ``direct_url.json`` 判断是否为可编辑源码安装。"""
    if dist is None:
        return False
    try:
        raw = dist.read_text("direct_url.json")
    except Exception:
        return False
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        payload = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    dir_info = payload.get("dir_info")
    return isinstance(dir_info, dict) and dir_info.get("editable") is True


def detect_install_method() -> str:
    """粗略检测 bb-sync 的安装方式，用于给出对应的升级命令。

    返回 ``uv_tool`` / ``pipx`` / ``editable`` / ``pip`` 之一。只读取标准库
    元数据与解释器路径，不启动子进程、不访问网络。
    """
    paths_seen: list[str] = []
    with contextlib.suppress(Exception):
        paths_seen.append(str(Path(sys.prefix)))
    with contextlib.suppress(Exception):
        paths_seen.append(str(Path(sys.executable)))
    dist = _distribution()
    if dist is not None:
        with contextlib.suppress(Exception):
            paths_seen.append(str(dist.locate_file("")))
    normalized = tuple(path.replace("\\", "/").lower() for path in paths_seen)

    if any("/uv/tools/" in path or path.endswith("/uv/tools") for path in normalized):
        return "uv_tool"
    if any("/pipx/venvs/" in path or path.endswith("/pipx/venvs") for path in normalized):
        return "pipx"
    if _is_editable_distribution(dist):
        return "editable"
    return "pip"


def upgrade_command(method: str | None = None) -> str:
    """返回当前安装方式可直接复制执行的一行升级命令。"""
    resolved = method if method is not None else detect_install_method()
    return UPGRADE_COMMANDS.get(resolved, UPGRADE_COMMANDS["pip"])


def fetch_latest_release(timeout: float = REQUEST_TIMEOUT_SECONDS) -> ReleaseInfo | None:
    """请求 GitHub 最新稳定 release；任何网络/解析失败都返回 ``None``。"""
    req = request.Request(
        RELEASES_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"bb-sync/{__version__}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with request.urlopen(req, timeout=timeout) as response:
            payload = json.load(response)
    except (OSError, error.URLError, ValueError):
        return None
    except Exception:  # DNS / SSL / HTTP 协议异常等一律静默
        return None

    if not isinstance(payload, dict):
        return None
    if payload.get("draft") is True or payload.get("prerelease") is True:
        return None
    tag = payload.get("tag_name")
    if not isinstance(tag, str):
        return None
    version = _normalize_version(tag)
    if version is None:
        return None

    html_url = payload.get("html_url")
    if not isinstance(html_url, str) or not html_url:
        html_url = _release_url(version, tag)
    return ReleaseInfo(version=version, tag=tag, url=html_url)


def _cache_path() -> Path:
    """缓存文件路径；每次调用都从 ``paths`` 读取，方便测试隔离。"""
    return paths.BB_SYNC_HOME / CACHE_NAME


def _read_cache(path: Path | None = None) -> dict[str, Any] | None:
    """读取缓存；文件缺失、损坏或类型不对时都视为没有缓存。"""
    cache_path = _cache_path() if path is None else path
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_cache(
    *,
    checked_at: float,
    release: ReleaseInfo | None,
    path: Path | None = None,
) -> None:
    """原子写入缓存（临时文件 + ``os.replace``）；写入失败不影响调用方。"""
    payload: dict[str, Any] = {"checked_at": checked_at}
    if release is None:
        payload["latest_version"] = None
    else:
        payload.update(
            {
                "latest_version": release.version,
                "tag_name": release.tag,
                "release_url": release.url,
            }
        )

    cache_path = _cache_path() if path is None else path
    tmp_path: Path | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{cache_path.name}.",
            suffix=".tmp",
            dir=str(cache_path.parent),
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, cache_path)
        tmp_path = None
    except Exception:
        # 用户目录只读等情况下仍允许主命令正常执行；下次再尝试检查。
        pass
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def _cache_release(payload: dict[str, Any] | None) -> ReleaseInfo | None:
    """从缓存 JSON 还原 release；非法字段按无缓存处理。"""
    if payload is None:
        return None
    version = payload.get("latest_version")
    if not isinstance(version, str):
        return None
    normalized = _normalize_version(version)
    if normalized is None:
        return None

    tag = payload.get("tag_name")
    if not isinstance(tag, str) or not tag:
        tag = f"v{normalized}"
    url = payload.get("release_url")
    if not isinstance(url, str) or not url:
        url = _release_url(normalized, tag)
    return ReleaseInfo(version=normalized, tag=tag, url=url)


def _cache_checked_at(payload: dict[str, Any] | None) -> float | None:
    if payload is None:
        return None
    checked_at = payload.get("checked_at")
    if not isinstance(checked_at, (int, float)):
        return None
    return float(checked_at)


def _cache_fresh(checked_at: float | None, now: float) -> bool:
    if checked_at is None:
        return False
    return 0 <= now - checked_at < CACHE_TTL_SECONDS


def _outdated_info(current: str, release: ReleaseInfo | None) -> UpdateInfo | None:
    """把内部 release 转换为调用方需要展示的更新信息。"""
    if release is None or not is_outdated(current, release.version):
        return None
    return UpdateInfo(current=current, latest=release.version, release_url=release.url)


def _refresh_cache_in_background(
    handle: UpdateCheckHandle,
    cache_path: Path,
    checked_at: float,
    timeout: float,
    stale_release: ReleaseInfo | None,
) -> None:
    """后台线程入口：查询最新版本并写回缓存，任何异常都不外泄。"""
    release: ReleaseInfo | None = None
    try:
        try:
            release = fetch_latest_release(timeout=timeout)
        except Exception:
            release = None
        if release is None:
            handle.release = stale_release
            # 网络失败也写缓存，避免离线用户每次执行命令都反复尝试。
            _write_cache(checked_at=checked_at, release=stale_release, path=cache_path)
        else:
            handle.release = release
            _write_cache(checked_at=checked_at, release=release, path=cache_path)
    except Exception:
        if handle.release is None:
            handle.release = stale_release
    finally:
        handle.done.set()


def check_for_update(
    *,
    current: str | None = None,
    now: float | None = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> UpdateInfo | None:
    """同步检查并返回更新信息；保留给直接调用方与兼容旧行为。

    ``current`` / ``now`` / ``timeout`` 主要供测试注入；生产 CLI 使用
    :func:`start_update_check` 与 :func:`notify_if_outdated` 的非阻塞流程。
    """
    current_version = current or __version__
    # 源码直跑或开发版不提示更新：版本号本身不代表一个可升级的用户安装。
    if current_version == _SOURCE_DEV_VERSION or _disabled():
        return None

    checked_now = time.time() if now is None else now
    cache = _read_cache()
    cached_release = _cache_release(cache)
    if _cache_fresh(_cache_checked_at(cache), checked_now):
        return _outdated_info(current_version, cached_release)

    try:
        release = fetch_latest_release(timeout=timeout)
    except Exception:
        release = None
    if release is None:
        # 网络失败也写缓存，避免离线用户每次执行命令都等待超时；若之前拿到过
        # 最新的版本号，则保留它，只更新检查时间（旧 release 不会倒退）。
        _write_cache(checked_at=checked_now, release=cached_release)
        return _outdated_info(current_version, cached_release)

    _write_cache(checked_at=checked_now, release=release)
    return _outdated_info(current_version, release)


def start_update_check(
    *,
    current: str | None = None,
    now: float | None = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    json_mode: bool = False,
    quiet: bool = False,
) -> UpdateCheckHandle | None:
    """在命令分发阶段启动非阻塞更新检查。

    - 被静默条件屏蔽时返回 ``None``，不读缓存也不发起网络请求；
    - 缓存仍在 24 小时有效期内时直接返回已完成句柄，不发请求；
    - 缓存缺失或过期时启动后台 daemon 线程异步刷新并写回缓存。
    """
    try:
        current_version = current or __version__
        if current_version == _SOURCE_DEV_VERSION or _suppressed(json_mode=json_mode, quiet=quiet):
            return None

        checked_now = time.time() if now is None else now
        # 固化路径，避免后台线程在当前调用结束、测试恢复环境后才读取路径。
        cache_path = _cache_path()
        cache = _read_cache(cache_path)
        cached_release = _cache_release(cache)
        if _cache_fresh(_cache_checked_at(cache), checked_now):
            handle = UpdateCheckHandle(release=cached_release, stale_release=cached_release)
            handle.done.set()
            return handle

        handle = UpdateCheckHandle(stale_release=cached_release)
        thread = threading.Thread(
            target=_refresh_cache_in_background,
            args=(handle, cache_path, checked_now, timeout, cached_release),
            name="bb-sync-update-check",
            daemon=True,
        )
        handle.thread = thread
        thread.start()
        return handle
    except Exception:
        return None


def _emit_upgrade_notice(console: Console, info: UpdateInfo) -> None:
    """在 stderr 输出 gh 风格的 1–2 行升级提示。"""
    command = upgrade_command()
    console.warn(f"bb-sync 有新版本：{info.current} → {info.latest}")
    if info.release_url:
        console.hint(f"运行 {command} 升级；详情见 {info.release_url}")
    else:
        console.hint(f"运行 {command} 升级")


def notify_if_outdated(
    console: Console,
    *,
    current: str | None = None,
    now: float | None = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    handle: UpdateCheckHandle | None = None,
    json_mode: bool | None = None,
    quiet: bool | None = None,
) -> UpdateInfo | None:
    """读取更新结果并向 stderr 输出提示；异常一律吞掉，绝不改变主命令结果。

    若调用方已在命令分发阶段通过 :func:`start_update_check` 取得 ``handle``，
    这里只读取已完成结果或上次缓存，最多等待极短的
    ``MAX_NOTIFY_WAIT_SECONDS``；慢网络不会拖住主命令退出。
    """
    try:
        current_version = current or __version__
        if current_version == _SOURCE_DEV_VERSION:
            return None
        resolved_json = (
            bool(getattr(console, "json_mode", False)) if json_mode is None else json_mode
        )
        resolved_quiet = bool(getattr(console, "quiet", False)) if quiet is None else quiet
        if _suppressed(json_mode=resolved_json, quiet=resolved_quiet):
            return None

        checked_now = time.time() if now is None else now
        active = handle
        if active is None:
            active = start_update_check(
                current=current_version,
                now=checked_now,
                timeout=timeout,
                json_mode=resolved_json,
                quiet=resolved_quiet,
            )
        if active is None:
            return None

        if not active.done.is_set():
            active.done.wait(MAX_NOTIFY_WAIT_SECONDS)
        if active.done.is_set():
            release = active.release
        else:
            # 后台仍在慢网络里查询：本次先用上次缓存（若有），不阻塞退出。
            release = active.stale_release

        info = _outdated_info(current_version, release)
        if info is None:
            return None
        _emit_upgrade_notice(console, info)
        return info
    except Exception:  # 更新检查是附加功能，不能影响正常命令
        return None


__all__ = [
    "CACHE_NAME",
    "CACHE_TTL_SECONDS",
    "CI_ENV_VARS",
    "DISABLE_ENV",
    "DISABLE_ENVS",
    "MAX_NOTIFY_WAIT_SECONDS",
    "RELEASES_API",
    "REQUEST_TIMEOUT_SECONDS",
    "UPGRADE_COMMANDS",
    "ReleaseInfo",
    "UpdateCheckHandle",
    "UpdateInfo",
    "check_for_update",
    "detect_install_method",
    "fetch_latest_release",
    "is_outdated",
    "notify_if_outdated",
    "start_update_check",
    "upgrade_command",
]
