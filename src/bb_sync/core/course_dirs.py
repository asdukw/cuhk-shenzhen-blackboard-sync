"""课程目录归属。规划只读，写入时再次核对持久 ID，不按标题猜测学期。"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path

from bb_sync import paths
from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import Course
from bb_sync.browser.leases import FileLock
from bb_sync.core.activity import course_match_key
from bb_sync.core.errors import ConfigError
from bb_sync.core.output import Console

_MARKER = ".bb-sync-course.json"
_ID = re.compile(r"_\d+_1")
_GRADE_ID = re.compile(r"<!-- bb-sync:course-id (_\d+_1) -->")


def folder_name(course: Course, explicit_dirs: dict[str, str]) -> str:
    """返回首选目录名，最终目录还需核对磁盘归属与同名课程。"""
    if course.code and course.code in explicit_dirs:
        return explicit_dirs[course.code]
    return scraper.make_slug(course)


def _key(folder: Path) -> str:
    """识别大小写、Unicode 组合形式、符号链接及 .. 造成的别名。"""
    try:
        path = folder.resolve()
    except (OSError, RuntimeError):
        path = folder.absolute()
    return unicodedata.normalize("NFC", str(path)).casefold()


def _owner(folder: Path) -> str | None:
    """返回已确认的 ID，None 表示可用，空串表示有旧记录但无法确认归属。"""
    marker = folder / _MARKER
    grades = folder / "grades.md"
    announcements = folder / "announcements.md"
    try:
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            return ""
        if any(
            p.is_symlink() or (p.exists() and not p.is_file())
            for p in (marker, grades, announcements)
        ):
            return ""
        owner = None
        if marker.exists():
            with marker.open(encoding="utf-8") as stream:
                data = json.loads(stream.read(512))
            owner = data.get("course_id") if isinstance(data, dict) else None
            if not isinstance(owner, str) or not _ID.fullmatch(owner):
                return ""
        if grades.exists():
            with grades.open(encoding="utf-8") as stream:
                title = stream.readline(2048).strip()
                match = _GRADE_ID.fullmatch(stream.readline(256).strip())
            if not title.startswith("# ") or not match or (owner and owner != match[1]):
                return ""
            owner = match[1]
        if owner is None and folder.is_dir() and any(folder.iterdir()):
            # 旧版也可能只下载了附件，或者用户已手改公告标题。
            return ""
        return owner
    except (OSError, ValueError):
        return ""


def assign(catalog: list[Course], root: Path, explicit: dict[str, str]) -> None:
    """先为全目录分配稳定名字，再按用户选择和退役规则过滤。不会创建任何文件。"""
    previous: dict[str, list[str]] = defaultdict(list)
    try:
        for child in root.iterdir():
            if not child.is_dir() or child.is_symlink():
                continue
            if not ((child / _MARKER).exists() or (child / "grades.md").exists()):
                continue
            if owner := _owner(child):
                previous[owner].append(child.name)
    except OSError:
        # 列课与只读命令不依赖根目录可写。写入前会对实际目标再次校验。
        pass
    counts = Counter(_key(root / folder_name(c, explicit)) for c in catalog)
    for course in catalog:
        base = course.slug = folder_name(course, explicit)
        course.slug_matches = True
        owner = _owner(root / base)
        if course.code in explicit or not _ID.fullmatch(course.bb_id):
            course.slug_matches = owner == course.bb_id or (
                owner is None and counts[_key(root / base)] == 1
            )
            continue
        if owner == course.bb_id:
            continue
        known = previous[course.bb_id]
        if len(known) == 1:
            course.slug = known[0]
        elif owner is not None or counts[_key(root / base)] > 1 or known:
            course.slug = f"{base}_bb{course.bb_id}"


def resolve_retired_aliases(
    catalog: list[Course], retired: Collection[str], console: Console
) -> None:
    """课号或完整标题优先于另一门课的目录别名，单课查询也沿用全目录判定。"""
    names = {course_match_key(value) for c in catalog for value in (c.code, c.title) if value}
    configured = {course_match_key(entry) for entry in retired}
    for course in catalog:
        alias = course_match_key(course.slug)
        own = (course_match_key(course.code), course_match_key(course.title))
        if alias not in names or alias in own:
            continue
        course.slug_matches = False
        if alias in configured:
            console.warn(
                f"退役标识 {course.slug} 存在歧义，优先按课程代码或完整标题匹配，"
                f"不按目录名退役 {course.title} ({course.bb_id})。请用课程 ID 精确指定"
            )


def writable(
    courses: list[Course], root: Path, console: Console, *, catalog: list[Course]
) -> list[Course]:
    """按全目录检查最终路径，防止单课筛选掩盖共用目录或父课附件写入子课。"""
    counts = Counter(Path(_key(root / c.slug)) for c in catalog)
    nested: set[Path] = set()
    for key in counts:
        for parent in key.parents:
            if parent in counts:
                nested.update((parent, key))
    safe: list[Course] = []
    blocked = []
    for course in courses:
        folder = root / course.slug
        key = Path(_key(folder))
        owner = _owner(folder)
        if key not in nested and (owner == course.bb_id or (owner is None and counts[key] == 1)):
            safe.append(course)
        else:
            blocked.append(f"{course.title} ({course.bb_id}) → {folder}")
    if blocked:
        message = "课程目录冲突，未写入：" + "、".join(blocked)
        hint = "请为各课设置独立、互不嵌套的 course_dirs，或备份旧目录后使用自动命名"
        if not safe:
            raise ConfigError(message, hint)
        console.warn(f"{message}。{hint}")
    return safe


def check_owner(folder: Path, course: Course) -> None:
    if _owner(folder) not in (None, course.bb_id):
        raise ConfigError(f"课程目录归属发生变化，未写入 {folder}", "请核对 course_dirs 与课程 ID")


@contextmanager
def writing(folder: Path, course: Course) -> Iterator[None]:
    """按实际目录串行确认归属与首次写入，锁内不执行网络读取。"""
    key = hashlib.sha256(_key(folder).encode()).hexdigest()
    lock = FileLock(paths.BB_SYNC_HOME / "course-locks" / f"{key}.lock")
    if not lock.acquire(timeout=10):
        raise ConfigError(f"无法锁定课程目录，未写入 {folder}", "请检查缓存权限或稍后重试")
    try:
        check_owner(folder, course)
        yield
    finally:
        lock.release()


def claim(folder: Path, course: Course) -> None:
    """首次实际同步才记录 ID。独占创建，避免其他课程覆盖已有标记。"""
    if not _ID.fullmatch(course.bb_id):
        raise ConfigError(f"无法确认课程 ID，未写入 {folder}")
    with writing(folder, course):
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / _MARKER).open("x", encoding="utf-8") as stream:
                json.dump({"course_id": course.bb_id}, stream)
                stream.write("\n")
        except FileExistsError:
            check_owner(folder, course)
        except OSError as exc:
            raise ConfigError(f"无法保存课程归属：{folder}") from exc
