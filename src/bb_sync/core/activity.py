"""课程活跃度追踪、退役过滤与长期未更新提醒判定。

本模块仅使用 Python 标准库与轻量领域模型，**不在顶层导入 Playwright、Pydantic、Rich
或 Keyring**，保证冷启动与离线管理命令（如 ``bb-sync course retire``）零重依赖。

本地状态保存在 ``BB_SYNC_HOME/course_activity.json``（通过 :func:`bb_sync.paths.activity_file`
统一管理），写入一律采用同目录临时文件 + :func:`os.replace` 原子替换。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from bb_sync import paths
from bb_sync.blackboard.announcements import parse_announcement_date
from bb_sync.blackboard.models import Course, DueItem, StaleCourse

#: 活跃度状态文件版本号，便于未来平滑演进格式
ACTIVITY_SCHEMA_VERSION = 1

#: 课程代码模式（与 Course.__post_init__ 对齐）
_COURSE_CODE_RE = re.compile(r"^[A-Za-z]{3,4}\d{4}[A-Za-z]?$")

#: 扫描本地资料修改时间时忽略的非课件目录
_IGNORED_DIRS = frozenset({".git", ".venv"})

#: 需要用双引号包裹的命令行参数字符（兼容 PowerShell 与 zsh/bash）
_QUOTE_NEEDED_RE = re.compile(r'[\s"\'&|;<>()`$#]')


# ---------------------------------------------------------------- 课程匹配与过滤


def course_match_key(text: str) -> str:
    """把课程代码或标题归一为大小写不敏感、折叠空白的比较键。"""
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def normalize_course_identifier(raw: str) -> str:
    """规范化用户输入的课程标识：标准课程代码统一大写，其余保留原大小写并去首尾空白。"""
    cleaned = re.sub(r"\s+", " ", raw or "").strip()
    if _COURSE_CODE_RE.match(cleaned):
        return cleaned.upper()
    return cleaned


def matches_course(course: Course, identifier: str) -> bool:
    """判断配置中的单个课程标识（代码 / 标题 / 目录名 / 内部 ID）是否匹配课程。"""
    needle = course_match_key(identifier)
    if not needle:
        return False
    candidates = (course.code, course.title, course.bb_id, course.slug)
    return any(course_match_key(value) == needle for value in candidates if value)


def is_course_retired(course: Course, retired: Collection[str]) -> bool:
    """判断课程是否命中 ``retired`` 配置列表。"""
    return any(matches_course(course, entry) for entry in retired)


def filter_retired_courses(
    courses: Sequence[Course], retired: Collection[str]
) -> tuple[list[Course], list[Course]]:
    """把课程列表拆分为 ``(保留的活跃课程, 跳过的已退役课程)``。"""
    if not retired:
        return list(courses), []
    active: list[Course] = []
    skipped: list[Course] = []
    for course in courses:
        if is_course_retired(course, retired):
            skipped.append(course)
        else:
            active.append(course)
    return active, skipped


# ---------------------------------------------------------------- 活跃度模型与持久化


@dataclass(frozen=True)
class CourseActivityRecord:
    """单门课程持久化在 ``course_activity.json`` 中的活跃度记录。"""

    course_id: str
    code: str
    title: str
    first_seen_at: str  # ISO 日期（YYYY-MM-DD）
    last_activity_at: str  # ISO 日期（YYYY-MM-DD）
    last_seen_at: str  # ISO 日期（YYYY-MM-DD）
    announcement_digest: str | None = None
    due_digest: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "course_id": self.course_id,
            "code": self.code,
            "title": self.title,
            "first_seen_at": self.first_seen_at,
            "last_activity_at": self.last_activity_at,
            "last_seen_at": self.last_seen_at,
            "announcement_digest": self.announcement_digest,
            "due_digest": self.due_digest,
        }

    @classmethod
    def from_dict(cls, key: str, raw: object) -> CourseActivityRecord | None:
        if not isinstance(raw, dict):
            return None
        last_activity_at = raw.get("last_activity_at")
        if not isinstance(last_activity_at, str) or parse_iso_date(last_activity_at) is None:
            return None
        course_id = str(raw.get("course_id") or key)
        code = str(raw.get("code") or "")
        title = str(raw.get("title") or "")
        first_seen_raw = raw.get("first_seen_at")
        last_seen_raw = raw.get("last_seen_at")
        first_seen_at = (
            first_seen_raw
            if isinstance(first_seen_raw, str) and parse_iso_date(first_seen_raw) is not None
            else last_activity_at
        )
        last_seen_at = (
            last_seen_raw
            if isinstance(last_seen_raw, str) and parse_iso_date(last_seen_raw) is not None
            else last_activity_at
        )
        ann_digest = raw.get("announcement_digest")
        due_digest = raw.get("due_digest")
        return cls(
            course_id=course_id,
            code=code,
            title=title,
            first_seen_at=first_seen_at,
            last_activity_at=last_activity_at,
            last_seen_at=last_seen_at,
            announcement_digest=ann_digest if isinstance(ann_digest, str) else None,
            due_digest=due_digest if isinstance(due_digest, str) else None,
        )


@dataclass(frozen=True)
class CourseActivitySignal:
    """一次 ``bb-sync run`` 中针对单门课程观察到的活跃信号。"""

    course: Course
    downloaded: int = 0
    announcements: list[dict[str, str]] | None = None
    due_items: list[DueItem] = field(default_factory=list)
    due_complete: bool = True
    local_material_date: date | None = None


def parse_iso_date(value: str | None) -> date | None:
    """解析 ISO 日期（``YYYY-MM-DD``）或完整 ISO 时间戳，无效时返回 None。"""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        return datetime.fromisoformat(normalized).date()
    except ValueError:
        return None


def load_activity_store(path: Path | None = None) -> dict[str, CourseActivityRecord]:
    """读取本地课程活跃度状态；文件缺失、损坏或格式非法时静默返回空字典。"""
    target = path or paths.activity_file()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    entries = raw.get("courses")
    if not isinstance(entries, dict):
        return {}
    records: dict[str, CourseActivityRecord] = {}
    for key, value in entries.items():
        if not isinstance(key, str) or not key:
            continue
        record = CourseActivityRecord.from_dict(key, value)
        if record is not None:
            records[key] = record
    return records


def save_activity_store(store: dict[str, CourseActivityRecord], path: Path | None = None) -> Path:
    """以同目录临时文件 + ``os.replace`` 原子写入课程活跃度状态文件。"""
    target = path or paths.activity_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "version": ACTIVITY_SCHEMA_VERSION,
        "courses": {key: record.as_dict() for key, record in sorted(store.items())},
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target


# ---------------------------------------------------------------- 活跃信号提取与双重判定


def _announcements_digest(entries: Sequence[dict[str, str]]) -> str:
    """计算课程公告列表的稳定摘要，用于识别跨次同步中的公告增删改。"""
    normalized = sorted(
        (
            str(entry.get("title") or "").strip(),
            str(entry.get("posted_on") or "").strip(),
            str(entry.get("body_markdown") or entry.get("body") or "").strip(),
        )
        for entry in entries
    )
    raw = json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _due_digest(items: Sequence[DueItem]) -> str:
    """计算课程待办 / 作业 / 测验条目的稳定摘要，用于识别任务变化。"""
    normalized = sorted(
        (
            item.title.strip(),
            item.due_date.isoformat() if item.due_date else "",
            item.due_text.strip(),
            item.kind,
        )
        for item in items
    )
    raw = json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _latest_announcement_date(
    entries: Sequence[dict[str, str]] | None, *, today: date
) -> date | None:
    """提取公告列表中最晚且不晚于 ``today`` 的发布日期。"""
    if not entries:
        return None
    latest: date | None = None
    for entry in entries:
        parsed = parse_announcement_date(str(entry.get("posted_on") or ""), reference=today)
        if parsed is None or parsed > today:
            continue
        if latest is None or parsed > latest:
            latest = parsed
    return latest


def _latest_past_due_date(items: Sequence[DueItem], *, today: date) -> date | None:
    """提取不晚于 ``today`` 的最晚截止/考试日期，作为近期课程活动的历史信号。"""
    latest: date | None = None
    for item in items:
        if item.due_date is None or item.due_date > today:
            continue
        if latest is None or item.due_date > latest:
            latest = item.due_date
    return latest


def latest_course_material_date(course_dir: Path) -> date | None:
    """扫描课程本地目录已有资料（排除 ``announcements.md`` 与 ``.part``）的最近修改日期。

    仅用于首次为旧课程建立活跃度基线时的防误报参考：若用户升级前刚下载过课件，
    即使课程很久没发公告，也不会在首日被误判为长期未更新。
    """
    if not course_dir.exists() or not course_dir.is_dir():
        return None
    latest: date | None = None
    for path in course_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.name == "announcements.md" or path.name.endswith(".part"):
            continue
        if _IGNORED_DIRS.intersection(path.parts):
            continue
        try:
            mtime_date = datetime.fromtimestamp(path.stat().st_mtime).date()
        except OSError:
            continue
        if latest is None or mtime_date > latest:
            latest = mtime_date
    return latest


def has_future_deadline(due_items: Sequence[DueItem], *, today: date) -> bool:
    """判断课程是否存在尚未到期（``due_date >= today``）的未来 deadline。"""
    return any(item.due_date is not None and item.due_date >= today for item in due_items)


def update_course_activity(
    existing: CourseActivityRecord | None,
    signal: CourseActivitySignal,
    *,
    today: date,
) -> CourseActivityRecord:
    """根据本轮同步观察到的信号计算更新后的课程活跃度记录。

    首同步防误报基线策略：

    - 本轮有新下载/更新附件 → 直接以 ``today`` 为活跃日期；
    - 首次见到该课程且本轮无新下载时：
      - 若存在明确历史日期信号（公告发布日期、近期已过截止日期、或本地已有课件修改日期），
        取其中最近者（且不超过 ``today``）作为基线；
      - 若无任何明确历史日期信号（无公告、公告抓取失败或日期无法解析），以 ``today``
        初始化基线，避免第一天就误报退役；
    - 后续同步（已有记录）：单调不倒退；有新下载、公告列表变化或待办/作业列表变化时
      推进到 ``today``，同时吸收更新的公告发布日期或截止日期。
    """
    course = signal.course
    today_iso = today.isoformat()
    ann_digest = (
        _announcements_digest(signal.announcements)
        if signal.announcements is not None
        else (existing.announcement_digest if existing else None)
    )
    due_digest = (
        _due_digest(signal.due_items)
        if signal.due_complete
        else (existing.due_digest if existing else None)
    )
    latest_ann = _latest_announcement_date(signal.announcements, today=today)
    latest_past_due = _latest_past_due_date(signal.due_items, today=today)

    if existing is None:
        if signal.downloaded > 0:
            last_activity = today
        else:
            historical: list[date] = []
            if latest_ann is not None:
                historical.append(latest_ann)
            if latest_past_due is not None:
                historical.append(latest_past_due)
            if signal.local_material_date is not None:
                historical.append(min(signal.local_material_date, today))
            last_activity = min(max(historical), today) if historical else today
        first_seen_at = today_iso
    else:
        prev_activity = parse_iso_date(existing.last_activity_at) or today
        candidates: list[date] = [prev_activity]
        if signal.downloaded > 0:
            candidates.append(today)
        if (
            signal.announcements is not None
            and existing.announcement_digest is not None
            and ann_digest != existing.announcement_digest
        ):
            candidates.append(today)
        if (
            signal.due_complete
            and existing.due_digest is not None
            and due_digest != existing.due_digest
        ):
            candidates.append(today)
        if latest_ann is not None:
            candidates.append(latest_ann)
        if latest_past_due is not None:
            candidates.append(latest_past_due)
        last_activity = min(max(candidates), today)
        first_seen_at = existing.first_seen_at

    return CourseActivityRecord(
        course_id=course.bb_id,
        code=course.code,
        title=course.title,
        first_seen_at=first_seen_at,
        last_activity_at=last_activity.isoformat(),
        last_seen_at=today_iso,
        announcement_digest=ann_digest,
        due_digest=due_digest,
    )


def evaluate_courses(
    store: dict[str, CourseActivityRecord],
    signals: Sequence[CourseActivitySignal],
    *,
    stale_days: int,
    retired: Collection[str] = (),
    excluded: Collection[str] = (),
    today: date | None = None,
) -> tuple[dict[str, CourseActivityRecord], list[StaleCourse]]:
    """更新活跃度状态表，并按双重条件筛选可建议退役的课程。

    未在本轮同步出现的历史课程记录会原样保留（支持 ``--course`` 局部同步）。

    双重判定条件（全部满足才列入 ``stale_courses``）：

    1. ``stale_days > 0``，且课程未在 ``retired``（也未在 ``excluded``）中；
    2. 距 ``last_activity_at`` 已达到或超过 ``stale_days`` 天；
    3. 本轮待办扫描完整且该课程不存在尚未到期的未来 deadline（``due_date >= today``）。
    """
    day = today or date.today()
    updated = dict(store)
    stale: list[StaleCourse] = []

    for signal in signals:
        course = signal.course
        key = course.bb_id or course.code or course.title
        record = update_course_activity(updated.get(key), signal, today=day)
        updated[key] = record

        if stale_days <= 0:
            continue
        if is_course_retired(course, retired) or is_course_retired(course, excluded):
            continue
        if not signal.due_complete:
            continue
        if has_future_deadline(signal.due_items, today=day):
            continue

        last_date = parse_iso_date(record.last_activity_at)
        if last_date is None:
            continue
        inactive_days = (day - last_date).days
        if inactive_days >= stale_days:
            stale.append(
                StaleCourse(
                    course=course.code or course.title,
                    course_id=course.bb_id,
                    title=course.title,
                    inactive_days=inactive_days,
                    last_activity_at=record.last_activity_at,
                )
            )

    stale.sort(key=lambda item: (-item.inactive_days, item.course))
    return updated, stale


def _quote_cli_arg(value: str) -> str:
    """在提示命令中按需给含空格/特殊字符的课程名加双引号（兼容 PowerShell 与 bash/zsh）。"""
    if not _QUOTE_NEEDED_RE.search(value):
        return value
    escaped = value.replace('"', '\\"')
    return f'"{escaped}"'


def format_stale_hint(stale_courses: Sequence[StaleCourse], stale_days: int) -> str:
    """生成 ``bb-sync run`` 末尾的低打扰退役提示文案（用于 stderr / ``Console.hint``）。"""
    listed = "、".join(f"{item.course}（{item.inactive_days} 天）" for item in stale_courses)
    cmd_args = " ".join(_quote_cli_arg(item.course) for item in stale_courses)
    return (
        f"提示：以下课程已超过 {stale_days} 天无更新且无未到期任务：{listed}"
        f" — 可运行 bb-sync course retire {cmd_args} 退役"
    )


__all__ = [
    "ACTIVITY_SCHEMA_VERSION",
    "CourseActivityRecord",
    "CourseActivitySignal",
    "course_match_key",
    "evaluate_courses",
    "filter_retired_courses",
    "format_stale_hint",
    "has_future_deadline",
    "is_course_retired",
    "latest_course_material_date",
    "load_activity_store",
    "matches_course",
    "normalize_course_identifier",
    "parse_iso_date",
    "save_activity_store",
    "update_course_activity",
]
