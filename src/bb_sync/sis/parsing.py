"""SIS 查询中与浏览器无关的纯解析逻辑。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser

from bb_sync.core.errors import UsageError
from bb_sync.sis.models import CartItem, Meeting, Option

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
_CART_ROW_RE = re.compile(
    r"^\s*([A-Z]{2,5})\s*(\d{4}[A-Za-z]?)\s*-\s*([A-Za-z][A-Za-z0-9]*)\s*\(\s*(\d+)\s*\)\s*$"
)
_CART_NEXT_ANCHOR_RE = re.compile(
    r"<a\b[^>]*\bid=(['\"])(DERIVED_CLS_DTL_NEXT_PB[^'\"]*)\1",
    flags=re.IGNORECASE,
)
_CART_MSG_HTML_RE = re.compile(
    r"id=(['\"])DERIVED_SASSMSG_ERROR_TEXT\$\d+\1[^>]*>(.*?)</span>",
    flags=re.IGNORECASE | re.DOTALL,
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


def cart_item_from_cells(cells: Sequence[object]) -> CartItem | None:
    """把购物车表格的一行转成 :class:`CartItem`；无法识别的行返回 None。

    CUHK(SZ) SIS 购物车真实表头为：
    ``Select | Class | Days/Times | Room | Instructor | Units | Status | Validate Result``
    （无课程标题 / Description 列）。先按正则定位 ``DDA 5001-L02 (1065)`` 形式的课程标识，
    再按固定列偏移提取后续字段；空购物车页面只有一行
    “Your enrollment shopping cart is empty.”，这里返回 None。
    """
    values = [clean_text(str(cell)) for cell in cells]
    if not values:
        return None
    index = next(
        (i for i, value in enumerate(values) if _CART_ROW_RE.match(value)),
        None,
    )
    if index is None:
        return None
    match = _CART_ROW_RE.match(values[index])
    assert match is not None

    def pick(offset: int) -> str:
        position = index + offset
        return values[position] if position < len(values) else ""

    return CartItem(
        course_code=f"{match.group(1)}{match.group(2)}",
        title="",
        section=match.group(3).upper(),
        component="",
        class_number=match.group(4),
        days_times=pick(1),
        room=pick(2),
        instructor=pick(3),
        units=pick(4),
        status=pick(5),
    )


def cart_items_from_rows(rows: Sequence[Sequence[object]]) -> list[CartItem]:
    """把购物车表格的多行转成条目列表，自动跳过空行与表头。"""
    items: list[CartItem] = []
    for row in rows:
        item = cart_item_from_cells(row)
        if item is not None:
            items.append(item)
    return items


def cart_row_index(rows: Sequence[Sequence[object]], class_number: str) -> int | None:
    """在购物车表格里定位 class number 所在行；找不到返回 None。"""
    wanted = f"({class_number.strip()})"
    for index, row in enumerate(rows):
        if any(wanted in clean_text(str(cell)) for cell in row):
            return index
    return None


def cart_message(text: str) -> str:
    """从购物车页面文本中提取 PeopleSoft 的提示 / 错误信息。

    错误信息在 ``DERIVED_SASSMSG_ERROR_TEXT`` 里，但页面文本同样包含它；这里优先匹配
    已知句式，便于把 “not valid for this term”“last day to enroll has passed” 这类
    结果原样报给用户。
    """
    normalized = clean_text(text)
    patterns = (
        r"([A-Z]{2,5}\s*\d{4}[A-Z]?\s+has been added to your Shopping Cart\.)",
        r"(This class is already in your Shopping Cart\.[^.]*\.)",
        r"(The class number entered is not valid for this term\.)",
        r"(You are unable to enroll in this class at this time\.\s*[^.]*\.)",
        r"(You have already enrolled in this class[^.]*\.)",
        r"(This class is full[^.]*\.)",
        r"(You must select at least one class\.)",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized, flags=re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return ""


def cart_message_from_html(html: str) -> str:
    """从购物车响应 HTML 中取出 PeopleSoft 的提示 / 错误文本（支持单双引号与多条消息）。"""
    parts: list[str] = []
    for match in _CART_MSG_HTML_RE.finditer(html):
        raw = re.sub(r"<[^>]+>", " ", match.group(2))
        cleaned = clean_text(unescape(raw).replace("\xa0", " "))
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    return " ".join(parts)


def is_cart_success_message(html: str, message: str) -> bool:
    """判断购物车响应消息是否为 SIS 的成功确认提示。"""
    lowered_html = html.casefold()
    if "sssmsgsuccessframe" in lowered_html or "ps_cs_message_confirm_icn" in lowered_html:
        return True
    return "has been added to your shopping cart" in clean_text(message).casefold()


class _FirstFormParser(HTMLParser):
    """按浏览器 ``FormData`` 语义解析 HTML 首个 ``<form>`` 的字段与单选组状态。"""

    def __init__(self) -> None:
        super().__init__()
        self._in_form = False
        self._done_form = False
        self.fields: dict[str, str] = {}
        self.radio_groups: dict[str, list[bool]] = {}
        self._current_select: str | None = None
        self._select_options: list[tuple[str | None, bool, list[str]]] = []
        self._in_option = False
        self._option_disabled = False
        self._current_textarea: str | None = None
        self._textarea_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._done_form:
            return
        lowered_tag = tag.lower()
        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}
        attr_names = {k.lower() for k, _ in attrs}
        if lowered_tag == "form":
            self._in_form = True
            return
        if not self._in_form:
            return
        if lowered_tag == "option" and self._current_select is not None:
            self._in_option = True
            self._option_disabled = "disabled" in attr_names
            if not self._option_disabled:
                raw_val = attr_map["value"] if "value" in attr_names else None
                self._select_options.append((raw_val, "selected" in attr_names, []))
            return
        if "disabled" in attr_names:
            return
        name = attr_map.get("name", "")
        if lowered_tag == "input" and name:
            input_type = attr_map.get("type", "text").lower()
            if input_type in {"submit", "button", "image", "reset", "file"}:
                return
            if input_type == "radio":
                checked = "checked" in attr_names
                self.radio_groups.setdefault(name, []).append(checked)
                if checked:
                    self.fields[name] = attr_map.get("value", "on") or "on"
                return
            if input_type == "checkbox":
                if "checked" in attr_names:
                    self.fields[name] = attr_map.get("value", "on") or "on"
                return
            self.fields[name] = attr_map.get("value", "")
        elif lowered_tag == "select" and name:
            self._current_select = name
            self._select_options = []
        elif lowered_tag == "textarea" and name:
            self._current_textarea = name
            self._textarea_chunks = []

    def handle_data(self, data: str) -> None:
        if not self._in_form:
            return
        if self._in_option and not self._option_disabled and self._select_options:
            self._select_options[-1][2].append(data)
        elif self._current_textarea is not None:
            self._textarea_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_form:
            return
        lowered_tag = tag.lower()
        if lowered_tag == "option":
            self._in_option = False
            self._option_disabled = False
        elif lowered_tag == "select" and self._current_select is not None:
            resolved: list[tuple[str, bool]] = []
            for raw_val, is_selected, chunks in self._select_options:
                val = raw_val if raw_val is not None else clean_text("".join(chunks))
                resolved.append((val, is_selected))
            selected_vals = [val for val, is_selected in resolved if is_selected]
            if selected_vals:
                self.fields[self._current_select] = selected_vals[-1]
            elif resolved:
                self.fields[self._current_select] = resolved[0][0]
            self._current_select = None
            self._select_options = []
            self._in_option = False
        elif lowered_tag == "textarea" and self._current_textarea is not None:
            self.fields[self._current_textarea] = "".join(self._textarea_chunks)
            self._current_textarea = None
            self._textarea_chunks = []
        elif lowered_tag == "form":
            self._in_form = False
            self._done_form = True


def extract_form_fields_from_html(html: str) -> dict[str, str]:
    """按浏览器 ``FormData`` 语义提取 HTML 首个 ``<form>`` 中的可提交字段。"""
    parser = _FirstFormParser()
    parser.feed(html)
    parser.close()
    return parser.fields


def extract_cart_next_action(html: str) -> str | None:
    """提取 ``Enrollment Preferences`` 等加车中间页 ``Next`` 锚点按钮的 ``ICAction``。

    严格匹配 ``<a>`` 标签上的 ``DERIVED_CLS_DTL_NEXT_PB...``，避免误匹配外层
    ``<span>`` 的 ``$$span`` 包装节点 ID。
    """
    match = _CART_NEXT_ANCHOR_RE.search(html)
    return match.group(2) if match else None


def needs_manual_cart_selection(html: str) -> bool:
    """判断加车中间页是否包含需要用户手动选择的单选组（如关联教学班选择页）。"""
    parser = _FirstFormParser()
    parser.feed(html)
    parser.close()
    return any((not any(checks)) or len(checks) > 1 for checks in parser.radio_groups.values())


def cart_blocked_hint(*, message: str, term_label: str, window: str = "") -> str:
    """把 SIS 的拒绝原因翻译成用户能直接照做的中文提示。

    只在识别到“学期不匹配”或“选课窗口已关闭”时返回提示；其他错误返回空字符串，
    由调用方原样展示 SIS 原文，避免编造原因。
    """
    normalized = clean_text(message).casefold()
    term = clean_text(term_label) or "当前学期"
    if "not valid for this term" in normalized:
        parts = [f"购物车现在对应 {term}，这门课不属于该学期。"]
        if window:
            parts.append(f"{term} 的选课窗口是 {window}。")
        parts.append("等目标学期开放选课后，再运行同一条命令即可加入购物车。")
        return "".join(parts)
    if "last day to enroll has passed" in normalized:
        parts = [f"{term} 的选课已经截止，SIS 不再接受加入购物车。"]
        if window:
            parts.append(f"该学期窗口是 {window}。")
        parts.append("下一个学期开放选课后可以再用同一条命令。")
        return "".join(parts)
    return ""


_SIS_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
_SIS_DATE_RE = re.compile(
    r"(\d{4})\s+([A-Za-z]+)\s+(\d{1,2})(?:\s+(\d{1,2}:\d{2}))?",
)


def pick_latest_cart_term_index(rows: Sequence[Sequence[str]]) -> tuple[int, str]:
    """从 Shopping Cart 的 ``Select Term`` 表格行中选出最新学期的行索引与标签。

    每行形如 ``["", "2026-27 Term 2", "Postgraduate Taught", "CUHK(SZ)"]``；
    优先按真实学期顺序选择最新学期，无法解析时回退到末行。
    """
    if not rows:
        return 0, ""
    best_index: int | None = None
    best_order: tuple[int, int] | None = None
    best_label = ""
    for index, row in enumerate(rows):
        label = ""
        order: tuple[int, int] | None = None
        for cell in row:
            cleaned = clean_text(str(cell))
            if not cleaned:
                continue
            parsed_order = _term_order(cleaned)
            if parsed_order is not None:
                label = cleaned
                order = parsed_order
                break
            if not label:
                label = cleaned
        if order is not None and (best_order is None or order >= best_order):
            best_order = order
            best_index = index
            best_label = label
    if best_index is not None:
        return best_index, best_label
    fallback_index = len(rows) - 1
    fallback_label = next(
        (clean_text(str(cell)) for cell in rows[fallback_index] if clean_text(str(cell))),
        "",
    )
    return fallback_index, fallback_label


def format_sis_date(text: str) -> str:
    """把 SIS 的 ``2026 September 4 09:00`` 转成 ``2026-09-04 09:00``。"""
    match = _SIS_DATE_RE.search(clean_text(text))
    if not match:
        return clean_text(text)
    month = _SIS_MONTHS.get(match.group(2).casefold())
    if month is None:
        return clean_text(text)
    date = f"{int(match.group(1)):04d}-{month:02d}-{int(match.group(3)):02d}"
    if match.group(4):
        return f"{date} {match.group(4)}"
    return date


__all__ = [
    "CourseCode",
    "SectionHeading",
    "clean_text",
    "cart_item_from_cells",
    "cart_items_from_rows",
    "cart_message",
    "cart_message_from_html",
    "cart_blocked_hint",
    "cart_row_index",
    "course_title_from_detail",
    "extract_cart_next_action",
    "extract_consent",
    "extract_form_fields_from_html",
    "format_sis_date",
    "is_cart_success_message",
    "meetings_from_rows",
    "needs_manual_cart_selection",
    "parse_course_code",
    "parse_optional_int",
    "parse_section_label",
    "pick_latest_cart_term_index",
    "resolve_career",
    "resolve_term",
]
