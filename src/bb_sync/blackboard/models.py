"""Blackboard 领域模型与站点常量。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

BASE = "https://bb.cuhk.edu.cn"

#: 公告测验和考试的回看期。任务提取与旧清单缺失保护使用同一截止日。
PAST_EVENT_RETENTION_DAYS = 7

#: ADFS 页面元素选择器
ADFS_USER = "input[name='userNameInput'], #userNameInput"
ADFS_PASS = "input[name='PasswordInput'], #passwordInput"
ADFS_NEXT = "#nextButton, #submitButton"  # 第一页「下一步」
ADFS_SUBMIT = "#submitButton, #nextButton, span.submit"  # 密码页「登录」
LOGIN_URL = f"{BASE}/webapps/login/"

PORTAL_HOME = f"{BASE}/webapps/portal/execute/tabs/tabAction?tab_tab_group_id=_1_1"
PORTAL_COURSES = f"{BASE}/webapps/portal/execute/tabs/tabAction?tab_tab_group_id=_25_1"
ANNOUNCEMENT_URL = (
    f"{BASE}/webapps/blackboard/execute/announcement?method=search&context=mybb&viewChoice=3"
)


@dataclass
class Course:
    """一门课程。"""

    bb_id: str  # e.g. _12345_1
    title: str  # 原始标题
    code: str = ""  # 提取的课程代码，如 CSC5010
    slug: str = ""  # 本地文件夹名

    def __post_init__(self) -> None:
        m = re.search(r"\b([A-Z]{3,4}\d{4}[A-Z]?)\b", self.title.upper())
        if m:
            self.code = m.group(1)

    def as_dict(self) -> dict[str, str]:
        return {"id": self.bb_id, "code": self.code, "title": self.title, "folder": self.slug}


@dataclass
class FileItem:
    """内容区里的一个待下载条目。"""

    name: str | None
    url: str
    category: str  # lectures / assignments / tutorials / other
    folder_hint: str = ""  # 内容区路径提示


@dataclass(frozen=True)
class ContentEntry:
    """一个内容条目。正文与原链接仅用于本次解析，不随 JSON 输出。"""

    course_id: str
    content_id: str
    title: str
    body_text: str
    source_url: str
    href: str = ""
    icon_alt: str = ""
    folder: str = ""


@dataclass
class ContentScan:
    """一次课程目录遍历，文件和正文共享已访问页面。"""

    files: list[FileItem] = field(default_factory=list)
    entries: list[ContentEntry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    pages: int = 0
    retries: int = 0


@dataclass(frozen=True)
class DeadlineEvidence:
    """一个来源的原始日期与时刻。未提及时间时保留空值。"""

    source: str
    day: date | None
    text: str
    time: str = ""
    url: str = ""
    year_inferred: bool = False
    clock_unparsed: bool = False  # 仅对应当前截止分句，不从含旧时间的原文回推。
    grade_title_ambiguous: bool = False  # My Grades 同名行可能没有日期，不能按标题绑定。

    @property
    def display_text(self) -> str:
        if self.source == "columns":
            return f"{self.day} {self.time}（北京时间）"
        return self.text

    def as_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "date": self.day.isoformat() if self.day else None,
            "time": self.time or None,
            "text": self.text,
            "url": self.url,
            **({"year_inferred": True} if self.year_inferred else {}),
        }


@dataclass(frozen=True)
class EventChange:
    """公告明确的考试或测验变更。缺失原日期时不自动撤下旧清单行。"""

    kind: str
    title: str
    old_date: date | None
    new_date: date | None
    text: str
    cancelled: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "title": self.title,
            "old_date": self.old_date.isoformat() if self.old_date else None,
            "new_date": self.new_date.isoformat() if self.new_date else None,
            "text": self.text,
            "cancelled": self.cancelled,
        }


@dataclass(frozen=True)
class ContentStep:
    """汇总前一个交付步骤的日期。end 仅用于区间。"""

    channel: str
    day: date
    end: date | None
    time: str
    year_inferred: bool
    pending_revision: bool = False  # 成对交付后没有指明适用副本的改期


@dataclass(frozen=True)
class ContentSnapshot:
    """仅供本轮复查，不保留正文，也不进入 JSON 或任务相等性判断。"""

    has_body: bool
    limits: frozenset[str]
    steps: tuple[ContentStep, ...]
    original_title: str = ""


@dataclass(frozen=True)
class DueItem:
    """来自 To Do、公告或课程内容的待办。

    ``aliases`` 保存旧式无来源条目中的公告别名。扫描时，编号不同的作业
    即使同日截止也分别记录，避免把勾选或截止时间带给另一份作业。
    """

    course_id: str
    course_code: str
    course_title: str
    title: str
    due_date: date | None
    due_text: str = ""
    kind: str = "task"  # task 来自 To Do，assignment 为作业，quiz / exam 为测验和考试
    aliases: tuple[str, ...] = ()
    content_id: str = ""
    provider: str = ""
    source_url: str = ""
    sources: tuple[str, ...] = ()
    due_window: tuple[date, date] | None = None
    deliverables: tuple[str, ...] = ()
    requirements: tuple[str, ...] = ()
    review_reasons: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    content_due_text: str = ""
    deadline_evidence: tuple[DeadlineEvidence, ...] = ()
    due_time: str = ""
    date_conflict: bool = False
    window_year_inferred: bool = False
    content_snapshot: ContentSnapshot | None = field(default=None, repr=False, compare=False)
    # 仅用于回核独立评分项。合并后的显示名可能已去掉课程号或「提交入口」。
    grade_title: str = field(default="", repr=False, compare=False)

    @property
    def needs_review(self) -> bool:
        return bool(self.review_reasons)

    @property
    def year_unverified(self) -> bool:
        """选中的日期或区间仅由缺年原文推断，没有另一条明确日期佐证。"""
        if self.due_date is None:
            return self.due_window is not None and self.window_year_inferred
        stamps = [e for e in self.deadline_evidence if e.day and e.day == self.due_date]
        return bool(stamps) and all(e.year_inferred for e in stamps)

    @property
    def course_label(self) -> str:
        """优先显示课程代码，没有代码时退回原始标题。"""
        return self.course_code or self.course_title or self.course_id

    def as_dict(self) -> dict[str, object]:
        return {
            "course_id": self.course_id,
            "course_code": self.course_code,
            "course_title": self.course_title,
            "title": self.title,
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "due_text": self.due_text,
            "kind": self.kind,
            "aliases": list(self.aliases),
            "sources": list(self.sources),
            "content_id": self.content_id,
            "source_url": self.source_url,
            "provider": self.provider,
            "due_window": (
                {
                    "start": self.due_window[0].isoformat(),
                    "end": self.due_window[1].isoformat(),
                    **({"year_inferred": True} if self.window_year_inferred else {}),
                }
                if self.due_window
                else None
            ),
            "deliverables": list(self.deliverables),
            "requirements": list(self.requirements),
            "evidence": list(self.evidence),
            "content_due_text": self.content_due_text,
            "due_time": self.due_time or None,
            "date_conflict": self.date_conflict,
            "deadline_evidence": [e.as_dict() for e in self.deadline_evidence],
            "needs_review": self.needs_review,
            "review_reasons": list(self.review_reasons),
            # 扫描只读截止栏，不判断回执或个人提交状态。
            "submission_status": "unknown",
        }


@dataclass(frozen=True)
class AssignmentLink:
    """课程内容区里的一个作业提交入口。"""

    title: str
    url: str
    content_id: str

    def as_dict(self) -> dict[str, str]:
        return {"title": self.title, "url": self.url, "content_id": self.content_id}


@dataclass(frozen=True)
class SubmissionItem:
    """My Grades 里的一行作业 / 评分项，按需补上提交回执。"""

    course_id: str
    course_code: str
    course_title: str
    title: str
    status: str = "unknown"  # submitted / graded / grading / upcoming / unknown
    due_text: str = ""
    last_activity: str = ""
    grade: str = ""
    points_possible: str = ""
    content_id: str = ""
    submitted_at: str = ""
    files: tuple[str, ...] = ()

    @property
    def course_label(self) -> str:
        return self.course_code or self.course_title or self.course_id

    def as_dict(self) -> dict[str, object]:
        return {
            "course_id": self.course_id,
            "course_code": self.course_code,
            "course_title": self.course_title,
            "title": self.title,
            "status": self.status,
            "due_text": self.due_text,
            "last_activity": self.last_activity,
            "grade": self.grade,
            "points_possible": self.points_possible,
            "content_id": self.content_id,
            "submitted_at": self.submitted_at,
            "files": list(self.files),
        }


@dataclass
class StatusStats:
    """一次 ``bb-sync status`` 的汇总。"""

    courses: list[str] = field(default_factory=list)
    items: list[SubmissionItem] = field(default_factory=list)
    failed: int = 0  # My Grades 读取失败的课程数

    @property
    def total(self) -> int:
        return len(self.items)

    def as_dict(self) -> dict[str, object]:
        return {
            "courses": self.courses,
            "failed": self.failed,
            "total": self.total,
            "items": [item.as_dict() for item in self.items],
        }


@dataclass(frozen=True)
class SavedFile:
    """本次同步新落盘的一个文件。"""

    course: str  # 课程代码；没有代码时退回课程标题
    category: str  # lectures / assignments / tutorials / other
    name: str  # 相对课程目录的路径，如 assignments/hw2/report.pdf
    path: str = ""  # 绝对路径，便于脚本直接取用

    def as_dict(self) -> dict[str, str]:
        return {
            "course": self.course,
            "category": self.category,
            "name": self.name,
            "path": self.path,
        }


class DueFileStatus(StrEnum):
    """待办扫描与落盘结果。两个命令共用，独立于附件下载统计。"""

    WRITTEN = "written"
    UNCHANGED = "unchanged"
    DRY_RUN = "dry_run"
    SKIPPED_INCOMPLETE = "skipped_incomplete"
    SKIPPED_SCOPE = "skipped_scope"

    @property
    def complete(self) -> bool:
        return self in (self.WRITTEN, self.UNCHANGED, self.DRY_RUN)

    def as_dict(self) -> dict[str, object]:
        return {"due_complete": self.complete, "due_file_status": self.value}


@dataclass(frozen=True)
class DueCoverage:
    """每门课分别记录各来源的读取结果，多处失败也只计一门。"""

    course_id: str
    course: str
    todo_ok: bool
    announcement_ok: bool
    content_pages: int
    content_entries: int
    content_errors: tuple[str, ...]
    grades_error: str = ""
    grade_dates: int = 0
    detail_pages: int = 0
    detail_dates: int = 0
    detail_errors: tuple[str, ...] = ()
    content_retries: int = 0
    page_retries: int = 0
    columns_status: str = "skipped"
    columns_used: int = 0
    column_dates: int = 0
    column_notes: tuple[str, ...] = ()
    unmatched_columns: tuple[dict[str, str], ...] = ()
    ambiguous_announcements: tuple[str, ...] = ()
    content_rechecks: int = 0
    announcement_rechecks: int = 0
    announcement_error: str = ""
    event_changes: tuple[EventChange, ...] = ()
    todo_error: str = ""

    @property
    def complete(self) -> bool:
        return (
            self.todo_ok
            and self.announcement_ok
            and not self.unmatched_columns
            and not (self.content_errors or self.grades_error or self.detail_errors)
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "course_id": self.course_id,
            "course": self.course,
            "todo_ok": self.todo_ok,
            "todo_error": self.todo_error,
            "announcement_ok": self.announcement_ok,
            "content_ok": not self.content_errors,
            "content_pages": self.content_pages,
            "content_entries": self.content_entries,
            "content_errors": list(self.content_errors),
            "grades_ok": not self.grades_error,
            "grade_dates": self.grade_dates,
            "grades_error": self.grades_error,
            "detail_ok": not self.detail_errors,
            "detail_pages": self.detail_pages,
            "detail_dates": self.detail_dates,
            "detail_errors": list(self.detail_errors),
            "content_retries": self.content_retries,
            "page_retries": self.page_retries,
            "columns_status": self.columns_status,
            "columns_used": self.columns_used,
            "column_dates": self.column_dates,
            "column_notes": list(self.column_notes),
            "unmatched_columns": list(self.unmatched_columns),
            "ambiguous_announcements": list(self.ambiguous_announcements),
            "content_rechecks": self.content_rechecks,
            "announcement_rechecks": self.announcement_rechecks,
            "announcement_error": self.announcement_error,
            **(
                {"event_changes": [c.as_dict() for c in self.event_changes]}
                if self.event_changes
                else {}
            ),
        }


def _due_summary(coverage: list[DueCoverage], items: list[DueItem]) -> dict[str, object]:
    return {
        "content_failed": sum(bool(row.content_errors) for row in coverage),
        "grades_failed": sum(bool(row.grades_error) for row in coverage),
        "detail_failed": sum(bool(row.detail_errors) for row in coverage),
        "date_conflicts": sum(item.date_conflict for item in items),
        "due_coverage": [row.as_dict() for row in coverage],
        "review_count": sum(item.needs_review for item in items),
    }


@dataclass
class SyncStats:
    """一次同步的统计结果。"""

    downloaded: int = 0
    exists: int = 0
    would_download: int = 0
    empty: int = 0
    failed: int = 0
    courses: list[str] = field(default_factory=list)
    #: 本次真正新落盘的文件（不含已存在 / dry-run），供末尾明细与 --json 使用
    files: list[SavedFile] = field(default_factory=list)
    due_file_status: DueFileStatus = DueFileStatus.SKIPPED_INCOMPLETE
    due_coverage: list[DueCoverage] = field(default_factory=list)
    due_items: list[DueItem] = field(default_factory=list)

    def bump(self, status: str) -> None:
        key = status.replace("-", "_")
        if hasattr(self, key):
            setattr(self, key, getattr(self, key) + 1)

    def as_dict(self) -> dict[str, object]:
        return {
            "downloaded": self.downloaded,
            "exists": self.exists,
            "would_download": self.would_download,
            "empty": self.empty,
            "failed": self.failed,
            "courses": self.courses,
            **self.due_file_status.as_dict(),
            **_due_summary(self.due_coverage, self.due_items),
            "due_items": [item.as_dict() for item in self.due_items],
            "files": [saved.as_dict() for saved in self.files],
        }


@dataclass
class DueStats:
    """一次 ``bb-sync due`` 的结果。"""

    path: str = ""
    items: list[DueItem] = field(default_factory=list)
    failed: int = 0  # Due / To Do 模块抓取失败的课程数
    announcement_failed: int = 0  # 公告抓取失败的课程数
    courses: list[str] = field(default_factory=list)
    due_file_status: DueFileStatus = DueFileStatus.SKIPPED_INCOMPLETE
    due_coverage: list[DueCoverage] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.items)

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "total": self.total,
            "failed": self.failed,
            "announcement_failed": self.announcement_failed,
            "courses": self.courses,
            **self.due_file_status.as_dict(),
            **_due_summary(self.due_coverage, self.items),
            "items": [item.as_dict() for item in self.items],
        }


__all__ = [
    "ADFS_NEXT",
    "ADFS_PASS",
    "ADFS_SUBMIT",
    "ADFS_USER",
    "ANNOUNCEMENT_URL",
    "AssignmentLink",
    "BASE",
    "LOGIN_URL",
    "PAST_EVENT_RETENTION_DAYS",
    "PORTAL_COURSES",
    "PORTAL_HOME",
    "ContentEntry",
    "ContentScan",
    "ContentSnapshot",
    "ContentStep",
    "Course",
    "DueCoverage",
    "DueFileStatus",
    "DueItem",
    "DueStats",
    "EventChange",
    "FileItem",
    "SavedFile",
    "StatusStats",
    "SubmissionItem",
    "SyncStats",
]
