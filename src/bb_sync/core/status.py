"""作业提交状态的纯解析逻辑。

浏览器抓取在 :mod:`bb_sync.blackboard.status`；本模块只处理已经取到的原始字段，
方便离线测试状态归一、文件名提取和作业入口匹配。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import parse_qs, unquote, urlparse

from bb_sync.blackboard.models import AssignmentLink, Course, SubmissionItem

#: 机器值 → 终端显示文案。
STATUS_LABELS = {
    "submitted": "已提交",
    "graded": "已评分",
    "grading": "评分中",
    "upcoming": "未提交",
    "unknown": "未知",
}

_DUE_PREFIX_RE = re.compile(r"^due\s*:\s*", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[0-9a-z\u4e00-\u9fff]+")
_FILE_EXT_RE = re.compile(
    r"\.(?:zip|pdf|docx?|pptx?|xlsx?|txt|md|ipynb|py|rar|7z|tar|gz|tgz)$",
    re.IGNORECASE,
)

#: My Grades 里的汇总行，不是作业 / 评分项。
_IGNORED_TITLES = frozenset({"weighted total", "total"})


def _clean(text: object) -> str:
    return " ".join(str(text or "").split())


def _compact(text: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", text.casefold())


def normalize_status(status_text: str, status_alt: str = "", row_class: str = "") -> str:
    """把 My Grades 的中英文状态归一成机器值。

    ``In Progress`` 只出现在状态图标的 ``alt`` 里，优先级要高于列表行的
    ``upcoming_item_row``：学生提交后重新开了一次尝试时，页面会同时显示
    「Upcoming」行样式和「In Progress」图标。
    """
    for source in (status_alt, status_text, row_class):
        folded = _clean(source).casefold()
        if "in progress" in folded or "in_progress" in folded or "进行中" in folded:
            return "grading"
    for source in (status_text, row_class):
        folded = _clean(source).casefold()
        if "submitted" in folded or "已提交" in folded:
            return "submitted"
        if "graded" in folded or "已评分" in folded:
            return "graded"
        if "upcoming" in folded or "未提交" in folded:
            return "upcoming"
    return "unknown"


def status_label(status: str) -> str:
    """返回状态的终端显示文案。"""
    return STATUS_LABELS.get(status, STATUS_LABELS["unknown"])


def parse_grade_rows(raw_rows: Iterable[dict[str, str]], course: Course) -> list[SubmissionItem]:
    """把 My Grades 的浏览器原始行转换成领域对象。"""
    items: list[SubmissionItem] = []
    for raw in raw_rows:
        title = _clean(raw.get("title"))
        if not title or title.casefold() in _IGNORED_TITLES:
            continue
        due_text = _DUE_PREFIX_RE.sub("", _clean(raw.get("due_text")))
        items.append(
            SubmissionItem(
                course_id=course.bb_id,
                course_code=course.code,
                course_title=course.title,
                title=title,
                status=normalize_status(
                    str(raw.get("status_text") or ""),
                    str(raw.get("status_alt") or ""),
                    str(raw.get("row_class") or ""),
                ),
                due_text=due_text,
                last_activity=_clean(raw.get("last_activity")),
                grade=_clean(raw.get("grade")),
                points_possible=_clean(raw.get("points_possible")),
            )
        )
    return items


def _file_name_from_href(href: str) -> str | None:
    """从 Blackboard 下载链接的 ``fileName`` 参数里取文件名。"""
    try:
        parsed = urlparse(href)
    except ValueError:
        # 回执页可能含损坏的无关链接，继续检查其他附件。
        return None
    if "/webapps/assignment/download" not in parsed.path:
        return None
    names = parse_qs(parsed.query).get("fileName") or []
    if not names:
        return None
    name = unquote(names[0]).strip()
    return name or None


def parse_submission_files(anchors: Iterable[dict[str, str]]) -> tuple[str, ...]:
    """提取 Review Submission History 里的提交文件名。

    只认作业下载链接和带 ``attachment`` 类的附件，避免把课程方的说明 PDF
    （``bbcswebdav`` 链接）误当成学生提交的文件。
    """
    files: list[str] = []
    seen: set[str] = set()
    for anchor in anchors:
        href = _clean(anchor.get("href"))
        text = _clean(anchor.get("text"))
        classes = _clean(anchor.get("cls")).casefold()
        name = _file_name_from_href(href)
        if name is None and "attachment" in classes and _FILE_EXT_RE.search(text):
            name = text
        if not name:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        files.append(name)
    return tuple(files)


def match_assignment_link(title: str, links: Iterable[AssignmentLink]) -> AssignmentLink | None:
    """按标题把 My Grades 行映射到内容区的提交入口。"""
    wanted = _clean(title)
    if not wanted:
        return None
    links = list(links)
    for link in links:
        if _clean(link.title).casefold() == wanted.casefold():
            return link

    compact_wanted = _compact(wanted)
    if not compact_wanted:
        return None
    for link in links:
        compact_link = _compact(link.title)
        if compact_link == compact_wanted:
            return link

    tokens_wanted = _TOKEN_RE.findall(wanted.casefold())
    if len(tokens_wanted) < 2:
        return None
    for link in links:
        tokens_link = _TOKEN_RE.findall(_clean(link.title).casefold())
        if len(tokens_link) < len(tokens_wanted):
            continue
        if tokens_link[: len(tokens_wanted)] == tokens_wanted:
            return link
    return None


def needs_receipt(item: SubmissionItem) -> bool:
    """是否值得为该行打开一次提交页补回执。"""
    return item.status in {"submitted", "graded", "grading"} or bool(item.last_activity)


__all__ = [
    "STATUS_LABELS",
    "match_assignment_link",
    "needs_receipt",
    "normalize_status",
    "parse_grade_rows",
    "parse_submission_files",
    "status_label",
]
