"""SIS 查询中与浏览器无关的纯解析逻辑。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from bb_sync.core.errors import UsageError
from bb_sync.sis.models import Meeting, Option

_COURSE_CODE_RE = re.compile(r"^\s*([A-Za-z]{2,5})[\s-]?(\d{4}[A-Za-z]?)\s*$")
_SECTION_LABEL_RE = re.compile(r"^\s*([A-Za-z0-9]+)\s*-\s*([A-Za-z]+)\s*\(\s*([^)]+?)\s*\)\s*$")
_TERM_LABEL_RE = re.compile(r"^(\d{4})-(\d{2}) (Term 1|Term 2|Summer Session)$")
_TERM_SHORTHAND_RE = re.compile(r"^(\d{4}-\d{2})-(?:term[-\s]?)?([12])$")
_TERM_SUMMER_RE = re.compile(r"^(\d{4}-\d{2})-(?:summer|s)$")
_UNRESTRICTED_CONSENT = frozenset(
    {
        "no special consent required",
        "no consent required",
        "none",
    }
)


@dataclass(frozen=True)
class CourseCode:
    """规范化后的课程代码。"""

    subject: str
    number: str

    @property
    def code(self) -> str:
        return f"{self.subject}{self.number}"


@dataclass(frozen=True)
class SectionHeading:
    """从 `L01-LEC(1124)` 这类标题解析出的教学班信息。"""

    section: str
    component: str
    class_number: str


def clean_text(text: str) -> str:
    """把页面文本里的换行和多余空白压成单空格。"""
    return " ".join(text.split())


def parse_course_code(raw: str) -> CourseCode:
    """解析 `MDS5111` / `MDS-5111` / `MDS 5111` 形式的课程代码。"""
    match = _COURSE_CODE_RE.match(raw)
    if not match:
        raise UsageError(
            f"课程代码格式不正确：{raw!r}",
            "示例：MDS5111（也支持 MDS 5111 / MDS-5111）",
        )
    return CourseCode(subject=match.group(1).upper(), number=match.group(2).upper())


def _normalize_label(text: str) -> str:
    return clean_text(text).casefold()


def _term_order(label: str) -> tuple[int, int] | None:
    match = _TERM_LABEL_RE.match(clean_text(label))
    if not match:
        return None
    phase = {"Term 1": 0, "Term 2": 1, "Summer Session": 2}[match.group(3)]
    return int(match.group(1)), phase


def _find_label(options: Sequence[Option], wanted: str) -> Option | None:
    normalized = _normalize_label(wanted)
    for option in options:
        if _normalize_label(option.label) == normalized:
            return option
    return None


def resolve_term(choice: str, terms: Sequence[Option], *, selected: str) -> Option:
    """把用户输入的学期解析为 SIS 下拉框选项。

    支持 `current`、`next`、SIS 原始值、完整标签，以及 `2026-27-2` /
    `2026-27-summer` 这类简写。`next` 按真实学期顺序计算，而不是按下拉框的
    字母顺序（SIS 把 Summer Session 排在同一学年的 Term 1 前面）。
    """
    if not terms:
        raise UsageError("SIS 的 Class Search 页面没有学期选项")
    current = next((option for option in terms if option.value == selected), None)
    if current is None:
        raise UsageError("无法识别 SIS 当前选中的学期")

    raw = clean_text(choice or "current")
    key = raw.casefold()
    if key == "current":
        return current
    if key == "next":
        current_order = _term_order(current.label)
        if current_order is not None:
            later = []
            for option in terms:
                order = _term_order(option.label)
                if order is not None and order > current_order:
                    later.append((order, option))
            if later:
                return min(later, key=lambda item: item[0])[1]
        index = next(i for i, option in enumerate(terms) if option.value == current.value)
        if index + 1 < len(terms):
            return terms[index + 1]
        raise UsageError("当前学期已经是 SIS 列表中的最后一个学期")

    exact_value = next((option for option in terms if option.value.casefold() == key), None)
    if exact_value is not None:
        return exact_value

    exact_label = _find_label(terms, raw)
    if exact_label is not None:
        return exact_label

    shorthand = _TERM_SHORTHAND_RE.match(key)
    if shorthand:
        wanted = f"{shorthand.group(1)} Term {shorthand.group(2)}"
        match = _find_label(terms, wanted)
        if match is not None:
            return match
    summer = _TERM_SUMMER_RE.match(key)
    if summer:
        wanted = f"{summer.group(1)} Summer Session"
        match = _find_label(terms, wanted)
        if match is not None:
            return match

    raise UsageError(
        f"找不到学期：{choice}",
        '可用 --term current / next / 2026-27-2 / 2620 / "2026-27 Term 2"',
    )


def resolve_career(choice: str, careers: Sequence[Option]) -> Option:
    """把用户输入的 career（如 TPG / UG）解析为 SIS 下拉框选项。"""
    if not careers:
        raise UsageError("SIS 的 Class Search 页面没有 career 选项")
    raw = clean_text(choice or "TPG")
    key = raw.casefold()
    for option in careers:
        if option.value.casefold() == key or _normalize_label(option.label) == key:
            return option
    choices = "、".join(f"{option.value}（{option.label}）" for option in careers if option.value)
    raise UsageError(f"找不到 career：{choice}", f"可选：{choices}")


def parse_section_label(label: str) -> SectionHeading:
    """解析 `L01-LEC(1124)` / `P01-PRA(1243)`。"""
    match = _SECTION_LABEL_RE.match(clean_text(label))
    if not match:
        raise ValueError(f"无法解析教学班标题：{label!r}")
    return SectionHeading(
        section=match.group(1).upper(),
        component=match.group(2).upper(),
        class_number=match.group(3).strip(),
    )


def parse_optional_int(text: str) -> int | None:
    """把 SIS 数字单元格转成 int；空值或非整数返回 None。"""
    normalized = clean_text(text).replace(",", "")
    if not re.fullmatch(r"-?\d+", normalized):
        return None
    return int(normalized)


def extract_consent(text: str) -> str:
    """从 Class Detail 正文中提取 Add Consent 的值。"""
    normalized = clean_text(text)
    match = re.search(r"\bAdd Consent\b\s*:?\s*", normalized, flags=re.IGNORECASE)
    if not match:
        return ""
    rest = normalized[match.end() :]
    stop = re.search(
        r"\b(?:Drop Consent|Class Availability|Class Notes|Description|Textbook/Other Materials)\b",
        rest,
        flags=re.IGNORECASE,
    )
    value = (rest[: stop.start()] if stop else rest).strip(" :;,-")
    if not value:
        return ""
    if value.casefold() in _UNRESTRICTED_CONSENT:
        return ""
    return value


def course_title_from_detail(title_line: str, section: str) -> str:
    """从 `MDS 5111 - L01 Python Programming` 中取出课程名。"""
    normalized = clean_text(title_line)
    _, separator, rest = normalized.partition(" - ")
    if not separator:
        return normalized
    rest = rest.strip()
    match = re.match(
        rf"^{re.escape(section)}(?:\s*-\s*|\s+)(.*)$",
        rest,
        flags=re.IGNORECASE,
    )
    return match.group(1).strip() if match else rest


def meetings_from_rows(rows: Sequence[Sequence[object]]) -> list[Meeting]:
    """把 Class Detail 的 meeting 表格行转成模型，保留固定列位置。"""
    meetings: list[Meeting] = []
    for row in rows:
        if len(row) < 4:
            continue
        values = [clean_text(str(cell)) for cell in row[:4]]
        if not any(values):
            continue
        meetings.append(
            Meeting(
                days_times=values[0],
                room=values[1],
                instructor=values[2],
                dates=values[3],
            )
        )
    return meetings


__all__ = [
    "CourseCode",
    "SectionHeading",
    "clean_text",
    "course_title_from_detail",
    "extract_consent",
    "meetings_from_rows",
    "parse_course_code",
    "parse_optional_int",
    "parse_section_label",
    "resolve_career",
    "resolve_term",
]
