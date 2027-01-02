"""SIS Browse Catalog 与 Course Outline 的纯 HTML 解析逻辑。

本模块仅使用 Python 标准库（绝不导入 Playwright / Rich / Pydantic），
确保冷启动安全且可在完全离线环境下进行充分单元测试。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser

from bb_sync.core.errors import NotFoundError
from bb_sync.sis.models import (
    AssessmentItem,
    CourseComponentItem,
    CourseOutline,
    GradeDescriptorItem,
    ReadingItem,
    TeachingPlanItem,
)
from bb_sync.sis.parsing import CourseCode, clean_text

_PAGEINFO_RE = re.compile(
    r"<div\b[^>]*\bid=(['\"])pt_pageinfo_win0\1[^>]*>",
    flags=re.IGNORECASE,
)
_PAGE_ATTR_RE = re.compile(r"\bpage=(['\"])([^'\"]+)\1", flags=re.IGNORECASE)
_AJAX_PAGE_ATTR_RE = re.compile(
    r"pt_pageinfo\.setAttribute\(\s*(['\"])Page\1\s*,\s*(['\"])([^'\"]+)\2\s*\)",
    flags=re.IGNORECASE,
)
_AJAX_STATE_NUM_RE = re.compile(
    r"ICStateNum\.value\s*=\s*['\"]?(\d+)['\"]?",
    flags=re.IGNORECASE,
)
_AJAX_FIELD_CDATA_RE = re.compile(
    r"<FIELD\b[^>]*><!\[CDATA\[(.*?)\]\]></FIELD>",
    flags=re.IGNORECASE | re.DOTALL,
)
_ADD_MSG_RE = re.compile(r"addMsg\((['\"])(.*?)\1\);", flags=re.DOTALL)
_SUBJECT_EXPAND_ID_RE = re.compile(r"^DERIVED_SSS_BCC_SSR_EXPAND_COLLAPS\$(\d+)$")
_SUBJECT_BOX_DIV_RE = re.compile(r"^win0divDERIVED_SSS_BCC_GROUP_BOX_1\$(\d+)$")
_SUBJECT_LABEL_SPAN_RE = re.compile(r"^DERIVED_SSS_BCC_GROUP_BOX_1\$\d+\$\$span\$(\d+)$")
_COURSE_LIST_TR_RE = re.compile(r"^trCOURSE_LIST\$(\d+)_row\d+$", flags=re.IGNORECASE)
_COURSE_TITLE_ID_RE = re.compile(r"^CRSE_TITLE\$(\d+)$")
_COURSE_NBR_ID_RE = re.compile(r"^CRSE_NBR(?:\$span)?\$(\d+)$")
_SUBJECT_PREFIX_RE = re.compile(r"^([A-Za-z]{2,6})\s*[-–—]\s*(.*)$")
_PRIVATE_BULLET_RE = re.compile(r"[\uf0a7\uf0b7\uf0d8\uf0fc]")
_FLOAT_RE = re.compile(r"-?\d+(?:\.\d+)?")
_WEEK_NUM_RE = re.compile(
    r"^(?:week\s*)?(\d+)(?:\s*[-–—~to]+\s*(\d+))?\b",
    flags=re.IGNORECASE,
)
_INDEXED_ID_RE = re.compile(r"^(.+)\$(\d+)$")

_CAREER_ALIASES: dict[str, tuple[str, ...]] = {
    "tpg": ("tpg", "postgraduate taught", "taught postgraduate"),
    "rpg": ("rpg", "postgraduate research", "research postgraduate"),
    "ug": ("ug", "undergraduate"),
}


@dataclass(frozen=True)
class CatalogSubject:
    """Browse Catalog 字母页中的一个学科分组。"""

    index: str
    subject: str
    label: str
    action_id: str
    expanded: bool


@dataclass(frozen=True)
class CatalogCourseRow:
    """Browse Catalog 展开后的一行课程记录。"""

    action_id: str
    course_number: str
    title: str
    subject_index: str = ""


@dataclass(frozen=True)
class CourseOffering:
    """``Select Course Offering`` 中间页的一条 offering 记录。"""

    action_id: str
    career: str
    campus: str
    academic_group: str
    academic_org: str


@dataclass(frozen=True)
class CourseDetailInfo:
    """``Course Detail`` 页面解析出的基础课程信息与动作 ID。"""

    headline: str
    career: str
    units: str
    grading_basis: str
    campus: str
    academic_group: str
    academic_org: str
    description: str
    has_outline_button: bool
    outline_action_id: str = ""
    return_action_id: str = ""


def clean_multiline_text(text: str) -> str:
    """清理大段多行文本：替换 Word 私有符号项目符、压平多余空行并保留段落结构。"""
    normalized = text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    normalized = _PRIVATE_BULLET_RE.sub("- ", normalized)
    lines = [" ".join(line.split()) for line in normalized.split("\n")]
    out: list[str] = []
    blank_run = 0
    for line in lines:
        if not line:
            blank_run += 1
            if blank_run <= 1 and out:
                out.append("")
            continue
        blank_run = 0
        out.append(line)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def clean_inline_text(text: str) -> str:
    """清理单行文本，同时把 Word 私有符号项目符替换掉。"""
    normalized = _PRIVATE_BULLET_RE.sub("", text.replace("\xa0", " "))
    return clean_text(normalized)


def parse_optional_float(text: str) -> float | None:
    """把权重或周学时单元格解析成浮点数；无法解析时返回 None。"""
    cleaned = clean_inline_text(text).replace("%", "").replace(",", "").strip()
    if not cleaned:
        return None
    if not _FLOAT_RE.fullmatch(cleaned):
        return None
    return float(cleaned)


def unwrap_peoplesoft_ajax_html(text: str) -> str:
    """若响应为 PeopleSoft AJAX XML 增量包，提取各 ``<FIELD><![CDATA[...]]></FIELD>`` 中的 HTML。"""
    if not text.lstrip().startswith("<?xml"):
        return text
    chunks = _AJAX_FIELD_CDATA_RE.findall(text)
    return "\n".join(chunks) if chunks else text


def extract_peoplesoft_state_num(text: str) -> str:
    """从 PeopleSoft AJAX XML 脚本中提取最新的 ``ICStateNum``。"""
    match = _AJAX_STATE_NUM_RE.search(text)
    return match.group(1) if match else ""


def parse_peoplesoft_page_name(html: str) -> str:
    """从 PeopleSoft 隐藏标记 ``pt_pageinfo_win0`` 或 AJAX 脚本中提取当前 ``Page`` 名称。"""
    match = _PAGEINFO_RE.search(html)
    if match:
        attr = _PAGE_ATTR_RE.search(match.group(0))
        if attr:
            return attr.group(2).strip()
    ajax = _AJAX_PAGE_ATTR_RE.search(html)
    return ajax.group(3).strip() if ajax else ""


def extract_peoplesoft_alert(html: str) -> str:
    """提取 PeopleSoft ``addMsg(...)`` 弹窗中的提示文本（如无大纲提示）。"""
    match = _ADD_MSG_RE.search(html)
    if not match:
        return ""
    raw = match.group(2)
    # 去掉隐藏标题和按钮，仅保留 alertmsg 正文
    alert_match = re.search(
        r"<div\b[^>]*id=['\"]?alertmsg['\"]?[^>]*>(.*?)</div>",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    body = alert_match.group(1) if alert_match else raw
    stripped = re.sub(r"<[^>]+>", " ", body)
    return clean_text(unescape(stripped).replace("\xa0", " "))


def headline_matches_course(headline: str, code: CourseCode) -> bool:
    """核对详情页 / 大纲页标题是否与目标课程代码一致，防止同学科串课。"""
    normalized = clean_inline_text(headline)
    if not normalized:
        return False
    pattern = re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(code.subject)}[\s-]*{re.escape(code.number)}(?![A-Za-z0-9])",
        flags=re.IGNORECASE,
    )
    return pattern.search(normalized) is not None


def course_title_from_outline_headline(headline: str, code: CourseCode) -> str:
    """从 ``DDA 5001 - Machine Learning`` 提取课程名 ``Machine Learning``。"""
    normalized = clean_inline_text(headline)
    if not normalized:
        return ""
    prefix = re.compile(
        rf"^\s*{re.escape(code.subject)}[\s-]*{re.escape(code.number)}\s*[-–—:]?\s*",
        flags=re.IGNORECASE,
    )
    stripped = prefix.sub("", normalized, count=1).strip()
    return stripped or normalized


class _CatalogSubjectsParser(HTMLParser):
    """解析 Browse Catalog 字母页中的学科列表与展开状态。"""

    def __init__(self) -> None:
        super().__init__()
        self.expand_actions: dict[str, tuple[str, bool]] = {}
        self.labels: dict[str, str] = {}
        self._active_expand_idx: str | None = None
        self._active_label_idx: str | None = None
        self._label_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        el_id = amap.get("id", "")
        if lowered == "a":
            m = _SUBJECT_EXPAND_ID_RE.match(el_id)
            if m:
                idx = m.group(1)
                self._active_expand_idx = idx
                self.expand_actions[idx] = (el_id, False)
        elif lowered == "img" and self._active_expand_idx is not None:
            src = amap.get("src", "").upper()
            alt = amap.get("alt", "").upper()
            if "COLLAPSE" in src or alt == "COLLAPSE":
                action_id, _ = self.expand_actions[self._active_expand_idx]
                self.expand_actions[self._active_expand_idx] = (action_id, True)
        elif lowered == "span":
            m = _SUBJECT_LABEL_SPAN_RE.match(el_id)
            if m:
                self._active_label_idx = m.group(1)
                self._label_chunks = []

    def handle_data(self, data: str) -> None:
        if self._active_label_idx is not None:
            self._label_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered == "a" and self._active_expand_idx is not None:
            self._active_expand_idx = None
        elif lowered == "span" and self._active_label_idx is not None:
            text = clean_inline_text("".join(self._label_chunks))
            if text:
                self.labels[self._active_label_idx] = text
            self._active_label_idx = None
            self._label_chunks = []


def parse_catalog_subjects(html: str) -> list[CatalogSubject]:
    """解析当前 Browse Catalog 页面中的所有学科分组与展开状态。"""
    parser = _CatalogSubjectsParser()
    parser.feed(unwrap_peoplesoft_ajax_html(html))
    parser.close()
    subjects: list[CatalogSubject] = []
    for idx in sorted(parser.expand_actions, key=int):
        action_id, expanded = parser.expand_actions[idx]
        label = parser.labels.get(idx, "")
        m = _SUBJECT_PREFIX_RE.match(label)
        subj_code = m.group(1).upper() if m else clean_inline_text(label).split(" ")[0].upper()
        subjects.append(
            CatalogSubject(
                index=idx,
                subject=subj_code,
                label=label,
                action_id=action_id,
                expanded=expanded,
            )
        )
    return subjects


def find_catalog_subject(html: str, subject: str) -> CatalogSubject | None:
    """在当前 Browse Catalog 页面里精确查找目标学科（如 ``DDA`` / ``MDS``）。"""
    wanted = subject.strip().upper()
    for item in parse_catalog_subjects(html):
        if item.subject == wanted:
            return item
    return None


@dataclass
class _TdCell:
    chunks: list[str] = field(default_factory=list)
    has_title_anchor: bool = False


@dataclass
class _TrFrame:
    table_depth: int
    subject_index: str
    direct_cells: list[_TdCell] = field(default_factory=list)
    active_td: _TdCell | None = None
    anchor_id: str = ""
    anchor_chunks: list[str] = field(default_factory=list)
    crse_nbr_chunks: list[str] = field(default_factory=list)
    in_anchor: bool = False
    in_crse_nbr: bool = False


class _CatalogCoursesParser(HTMLParser):
    """按最内层 ``<tr>`` 的直接子 ``<td>`` 解析展开学科中的课程链接。

    PeopleSoft 目录页存在多层嵌套 ``<table>``/``<tr>``。本解析器维护 ``table_depth``
    与 ``<tr>`` 栈，只把与最内层 ``<tr>`` 同深度的直接子 ``<td>`` 归属给该行，
    确保绝不会因外层 ``<tr>`` 误匹配其他课程号。
    """

    def __init__(self) -> None:
        super().__init__()
        self._table_depth = 0
        self._div_depth = 0
        self._subject_div_stack: list[tuple[int, str]] = []
        self._tr_stack: list[_TrFrame] = []
        self.rows: list[CatalogCourseRow] = []

    def _current_subject_index(self) -> str:
        return self._subject_div_stack[-1][1] if self._subject_div_stack else ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        el_id = amap.get("id", "")

        if lowered == "div":
            self._div_depth += 1
            m = _SUBJECT_BOX_DIV_RE.match(el_id)
            if m:
                self._subject_div_stack.append((self._div_depth, m.group(1)))
        elif lowered == "table":
            self._table_depth += 1
        elif lowered == "tr":
            subj_idx = self._current_subject_index()
            m_tr = _COURSE_LIST_TR_RE.match(el_id)
            if m_tr:
                subj_idx = m_tr.group(1)
            self._tr_stack.append(_TrFrame(table_depth=self._table_depth, subject_index=subj_idx))
        elif lowered == "td":
            if self._tr_stack and self._tr_stack[-1].table_depth == self._table_depth:
                cell = _TdCell()
                self._tr_stack[-1].direct_cells.append(cell)
                self._tr_stack[-1].active_td = cell
        elif lowered == "a":
            if (
                self._tr_stack
                and self._tr_stack[-1].table_depth == self._table_depth
                and _COURSE_TITLE_ID_RE.match(el_id)
            ):
                frame = self._tr_stack[-1]
                frame.anchor_id = el_id
                frame.in_anchor = True
                if frame.active_td is not None:
                    frame.active_td.has_title_anchor = True
        elif lowered == "span":
            if (
                self._tr_stack
                and self._tr_stack[-1].table_depth == self._table_depth
                and _COURSE_NBR_ID_RE.match(el_id)
            ):
                self._tr_stack[-1].in_crse_nbr = True

    def handle_data(self, data: str) -> None:
        if not self._tr_stack:
            return
        frame = self._tr_stack[-1]
        if frame.table_depth != self._table_depth:
            return
        if frame.active_td is not None:
            frame.active_td.chunks.append(data)
        if frame.in_anchor:
            frame.anchor_chunks.append(data)
        if frame.in_crse_nbr:
            frame.crse_nbr_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered == "div":
            if self._subject_div_stack and self._subject_div_stack[-1][0] == self._div_depth:
                self._subject_div_stack.pop()
            self._div_depth = max(0, self._div_depth - 1)
        elif lowered == "a":
            if self._tr_stack and self._tr_stack[-1].table_depth == self._table_depth:
                self._tr_stack[-1].in_anchor = False
        elif lowered == "span":
            if self._tr_stack and self._tr_stack[-1].table_depth == self._table_depth:
                self._tr_stack[-1].in_crse_nbr = False
        elif lowered == "td":
            if self._tr_stack and self._tr_stack[-1].table_depth == self._table_depth:
                self._tr_stack[-1].active_td = None
        elif lowered == "tr":
            if self._tr_stack and self._tr_stack[-1].table_depth == self._table_depth:
                frame = self._tr_stack.pop()
                if frame.anchor_id:
                    nbr = clean_inline_text("".join(frame.crse_nbr_chunks))
                    if not nbr:
                        for cell in frame.direct_cells:
                            if cell.has_title_anchor:
                                continue
                            candidate = clean_inline_text("".join(cell.chunks))
                            if candidate:
                                nbr = candidate
                                break
                    title = clean_inline_text("".join(frame.anchor_chunks))
                    self.rows.append(
                        CatalogCourseRow(
                            action_id=frame.anchor_id,
                            course_number=nbr,
                            title=title,
                            subject_index=frame.subject_index,
                        )
                    )
        elif lowered == "table":
            self._table_depth = max(0, self._table_depth - 1)


def parse_catalog_courses(
    html: str,
    *,
    subject_index: str | None = None,
) -> list[CatalogCourseRow]:
    """解析 Browse Catalog 页面中所有已展开的课程行（按最内层 ``<tr>`` 精确对齐）。"""
    parser = _CatalogCoursesParser()
    parser.feed(unwrap_peoplesoft_ajax_html(html))
    parser.close()
    if subject_index is None:
        return parser.rows
    if any(row.subject_index for row in parser.rows):
        return [row for row in parser.rows if row.subject_index == subject_index]
    return parser.rows


def find_catalog_course_action(
    html: str,
    code: CourseCode,
    *,
    subject_index: str | None = None,
) -> str | None:
    """按课号在已展开的课程列表中精确匹配对应的 ``CRSE_TITLE$<i>`` 动作 ID。"""
    wanted = code.number.strip().upper()
    for row in parse_catalog_courses(html, subject_index=subject_index):
        if row.course_number.strip().upper() == wanted:
            return row.action_id
    return None


class _IdTextParser(HTMLParser):
    """通用 PeopleSoft ID 文本提取器，同时记录指定标签的存在性。"""

    def __init__(self, *, tags: frozenset[str]) -> None:
        super().__init__()
        self._tags = tags
        self.values: dict[str, str] = {}
        self.anchor_ids: set[str] = set()
        self._active_tag: str | None = None
        self._active_id: str | None = None
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        el_id = amap.get("id", "")
        if lowered == "a" and el_id:
            self.anchor_ids.add(el_id)
        if lowered in self._tags and el_id:
            self._active_tag = lowered
            self._active_id = el_id
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._active_id is not None:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._active_tag == tag.lower() and self._active_id is not None:
            self.values[self._active_id] = "".join(self._chunks)
            self._active_tag = None
            self._active_id = None
            self._chunks = []


def parse_course_offerings(html: str) -> list[CourseOffering]:
    """解析 ``Select Course Offering``（``SSS_BCC_SEL_CRSE``）页面的 offering 列表。"""
    parser = _IdTextParser(tags=frozenset({"a"}))
    parser.feed(unwrap_peoplesoft_ajax_html(html))
    parser.close()
    indices: list[int] = []
    for el_id in parser.anchor_ids:
        m = re.fullmatch(r"CAREER\$(\d+)", el_id)
        if m:
            indices.append(int(m.group(1)))
    offerings: list[CourseOffering] = []
    for idx in sorted(indices):
        offerings.append(
            CourseOffering(
                action_id=f"CAREER${idx}",
                career=clean_inline_text(parser.values.get(f"CAREER${idx}", "")),
                campus=clean_inline_text(parser.values.get(f"CAMPUS${idx}", "")),
                academic_group=clean_inline_text(parser.values.get(f"ACAD_GROUP${idx}", "")),
                academic_org=clean_inline_text(parser.values.get(f"ACAD_ORG${idx}", "")),
            )
        )
    return offerings


def _career_matches(offering_career: str, wanted: str) -> bool:
    norm_offering = clean_inline_text(offering_career).casefold()
    norm_wanted = clean_inline_text(wanted).casefold()
    if not norm_wanted:
        return True
    if norm_offering == norm_wanted:
        return True
    for aliases in _CAREER_ALIASES.values():
        if norm_wanted in aliases:
            return norm_offering in aliases
    return re.search(rf"\b{re.escape(norm_wanted)}\b", norm_offering) is not None


def select_offering_order(
    offerings: Sequence[CourseOffering],
    *,
    career: str = "",
) -> list[CourseOffering]:
    """根据可选 ``career`` 过滤或排序 offering 尝试顺序。"""
    if not offerings:
        return []
    wanted = clean_inline_text(career)
    if not wanted:
        return list(offerings)
    matched = [item for item in offerings if _career_matches(item.career, wanted)]
    if not matched:
        available = "、".join(sorted({item.career for item in offerings if item.career}))
        raise NotFoundError(
            f"该课程目录中没有匹配 Career={wanted} 的 offering",
            f"可用 Career：{available}" if available else "可去掉 --career 自动尝试全部 offering",
        )
    return matched


def parse_course_detail(html: str) -> CourseDetailInfo:
    """解析 ``Course Detail``（``SSS_CRSE_OFFER_DTL``）页面元数据与大纲入口。"""
    parser = _IdTextParser(tags=frozenset({"span", "a"}))
    parser.feed(unwrap_peoplesoft_ajax_html(html))
    parser.close()
    vals = parser.values
    has_outline_btn = "CUSZ_SAA_DVW_SSR_RSLT_OUTCOME" in parser.anchor_ids
    return CourseDetailInfo(
        headline=clean_inline_text(vals.get("DERIVED_CRSECAT_DESCR200", "")),
        career=clean_inline_text(vals.get("SSR_CRSE_OFF_VW_ACAD_CAREER$0", "")),
        units=clean_inline_text(vals.get("DERIVED_CRSECAT_UNITS_RANGE$0", "")),
        grading_basis=clean_inline_text(vals.get("SSR_CRSE_OFF_VW_GRADING_BASIS$0", "")),
        campus=clean_inline_text(vals.get("CAMPUS_TBL_DESCR$0", "")),
        academic_group=clean_inline_text(vals.get("ACAD_GROUP_TBL_DESCR$0", "")),
        academic_org=clean_inline_text(vals.get("ACAD_ORG_TBL_DESCR$0", "")),
        description=clean_multiline_text(vals.get("SSR_CRSE_OFF_VW_DESCRLONG$0", "")),
        has_outline_button=has_outline_btn,
        outline_action_id="CUSZ_SAA_DVW_SSR_RSLT_OUTCOME" if has_outline_btn else "",
        return_action_id=(
            "DERIVED_SAA_CRS_RETURN_PB" if "DERIVED_SAA_CRS_RETURN_PB" in parser.anchor_ids else ""
        ),
    )


def build_detail_only_outline(
    code: CourseCode,
    detail: CourseDetailInfo,
    *,
    notice: str = "",
) -> CourseOutline:
    """在课程暂无官方 Course Outline 时，基于 Course Detail 构造只读降级结果。"""
    title = course_title_from_outline_headline(detail.headline, code)
    return CourseOutline(
        code=code.code,
        title=title,
        headline=detail.headline,
        has_outline=False,
        notice=clean_inline_text(notice),
        career=detail.career,
        units=detail.units,
        grading_basis=detail.grading_basis,
        campus=detail.campus,
        academic_group=detail.academic_group,
        academic_org=detail.academic_org,
        description_en=detail.description,
    )


class _CourseOutlineParser(HTMLParser):
    """解析 ``CUSZ_CRSE_OUT_READ`` Course Outline 页面全部字段与子表。"""

    def __init__(self) -> None:
        super().__init__()
        self.scalars: dict[str, str] = {}
        self.assess_desc: dict[int, str] = {}
        self.assess_weight: dict[int, str] = {}
        self.grade_val: dict[int, str] = {}
        self.grade_criteria: dict[int, str] = {}
        self.grade_note: dict[int, str] = {}
        self.comp_activity: dict[int, str] = {}
        self.comp_hours: dict[int, str] = {}
        self.plan_week: dict[int, str] = {}
        self.plan_content: dict[int, str] = {}

        # Reading 支持多个 Reading Type 分组以及 CUSZ_READING_OT_* / CUSZ_READING_* 两种前缀
        self._reading_group_seq = -1
        self._current_reading_type = ""
        self.reading_rows: dict[tuple[int, int], dict[str, str]] = {}

        self._active_tag: str | None = None
        self._active_id: str | None = None
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered not in {"span", "textarea"}:
            return
        amap = {k.lower(): (v or "") for k, v in attrs}
        el_id = amap.get("id", "")
        if not el_id:
            return
        if el_id == "DERIVED_CRSECAT_DESCR200" or el_id.startswith("CUSZ_"):
            self._active_tag = lowered
            self._active_id = el_id
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._active_id is not None:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._active_tag != tag.lower() or self._active_id is None:
            return
        el_id = self._active_id
        raw = "".join(self._chunks)
        self._active_tag = None
        self._active_id = None
        self._chunks = []

        self._record(el_id, raw)

    def _record(self, el_id: str, raw: str) -> None:
        if el_id in {
            "DERIVED_CRSECAT_DESCR200",
            "CUSZ_OUTLIN_STU_CUSZ_LANGUAGE_CD",
            "CUSZ_OUTLIN_STU_DESCRLONG",
            "CUSZ_OUTLIN_STU_CUSZ_CHN_DESCRLONG",
            "CUSZ_OUTLIN_STU_CUSZ_PREREQUISITES",
            "CUSZ_OUTLIN_STU_CUSZ_COREQUISITES",
            "CUSZ_OUTLIN_STU_CUSZ_CRSE_OUT",
            "CUSZ_OUTLIN_STU_CUSZ_CRSE_SYLLABUS",
            "CUSZ_OUTLIN_STU_CUSZ_CRSE_FEEDBACK",
            "CUSZ_GRADE_TYPE_CUSZ_TYPE$0",
        }:
            self.scalars[el_id] = raw
            return

        m = _INDEXED_ID_RE.match(el_id)
        if not m:
            return
        prefix, idx = m.group(1), int(m.group(2))

        if prefix == "CUSZ_ASSESSM_CUSZ_LAM_TYPE_DESC":
            self.assess_desc[idx] = raw
        elif prefix == "CUSZ_ASSESSM_LAM_WEIGHT":
            self.assess_weight[idx] = raw
        elif prefix == "CUSZ_GRADE_GRADE":
            self.grade_val[idx] = raw
        elif prefix == "CUSZ_GRADE_CUSZ_CRITERIA":
            self.grade_criteria[idx] = raw
        elif prefix == "CUSZ_GRADE_DESCR254":
            self.grade_note[idx] = raw
        elif prefix == "CUSZ_CRSE_COMP_ACTIVITYNAME":
            self.comp_activity[idx] = raw
        elif prefix == "CUSZ_CRSE_COMP_CUSZ_HOURS":
            self.comp_hours[idx] = raw
        elif prefix == "CUSZ_TEACH_PLAN_CUSZ_NUM1":
            self.plan_week[idx] = raw
        elif prefix == "CUSZ_TEACH_PLAN_CUSZ_ACTIVITYNAME":
            self.plan_content[idx] = raw
        elif prefix == "CUSZ_READ_TYPE_CUSZ_READING_TYPE":
            self._reading_group_seq += 1
            self._current_reading_type = clean_inline_text(raw)
        elif prefix.startswith(("CUSZ_READING_OT_", "CUSZ_READING_")):
            group_seq = max(self._reading_group_seq, 0)
            row = self.reading_rows.setdefault(
                (group_seq, idx),
                {
                    "reading_type": self._current_reading_type,
                    "title": "",
                    "chapter": "",
                    "isbn": "",
                    "author": "",
                },
            )
            if not row["reading_type"] and self._current_reading_type:
                row["reading_type"] = self._current_reading_type
            field_suffix = (
                prefix.removeprefix("CUSZ_READING_OT_")
                if prefix.startswith("CUSZ_READING_OT_")
                else prefix.removeprefix("CUSZ_READING_")
            )
            cleaned = clean_inline_text(raw)
            if field_suffix in {"CUSZ_TITLE1", "TITLE1"}:
                row["title"] = cleaned
            elif field_suffix in {"CUSZ_CHAPTER_NAME", "CHAPTER_NAME"}:
                row["chapter"] = cleaned
            elif field_suffix in {"CUSZ_ISBN", "ISBN"}:
                row["isbn"] = cleaned
            elif field_suffix in {"CUSZ_AUTHOR", "AUTHOR"}:
                row["author"] = cleaned
            elif cleaned and not row["title"]:
                # 兼容旧版或本科课程的单一 Reading materials 文本列
                row["title"] = cleaned


def _sort_teaching_plan(items: list[TeachingPlanItem]) -> list[TeachingPlanItem]:
    """当全部周次均为数字（如 ``1``、``8-9``、``10``）时按自然周次排序。

    PeopleSoft 默认按字典序返回周次（``1, 10, 11-13, 14, 2, ...``）；对非数字周次
    （如 ``DEC-JAN`` / ``LATE JAN``）保持原顺序，不强行重排。
    """
    if len(items) <= 1:
        return items
    keys: list[tuple[int, int, int]] = []
    for pos, item in enumerate(items):
        m = _WEEK_NUM_RE.match(item.week)
        if not m:
            return items
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else start
        keys.append((start, end, pos))
    indexed = list(zip(keys, items, strict=True))
    indexed.sort(key=lambda pair: pair[0])
    return [item for _, item in indexed]


def parse_course_outline_html(
    html: str,
    *,
    code: CourseCode,
    detail: CourseDetailInfo | None = None,
    notice: str = "",
) -> CourseOutline:
    """从 ``CUSZ_CRSE_OUT_READ`` HTML 解析完整 :class:`CourseOutline`。

    若页面标题与目标 ``code`` 不一致，抛出 :class:`ValueError` 防止跨课程串台。
    """
    parser = _CourseOutlineParser()
    parser.feed(unwrap_peoplesoft_ajax_html(html))
    parser.close()

    headline = clean_inline_text(
        parser.scalars.get("DERIVED_CRSECAT_DESCR200", "")
        or (detail.headline if detail is not None else "")
    )
    if headline and not headline_matches_course(headline, code):
        raise ValueError(
            f"Course Outline 页面标题与目标课程不一致：期望 {code.code}，实际 {headline!r}"
        )

    title = course_title_from_outline_headline(headline, code)
    description_en = clean_multiline_text(parser.scalars.get("CUSZ_OUTLIN_STU_DESCRLONG", "")) or (
        detail.description if detail is not None else ""
    )

    assessment: list[AssessmentItem] = []
    for idx in sorted(set(parser.assess_desc) | set(parser.assess_weight)):
        comp = clean_inline_text(parser.assess_desc.get(idx, ""))
        weight_raw = clean_inline_text(parser.assess_weight.get(idx, ""))
        if not comp and not weight_raw:
            continue
        assessment.append(
            AssessmentItem(
                component=comp,
                weight=parse_optional_float(weight_raw),
                weight_text=weight_raw,
            )
        )

    grade_descriptors: list[GradeDescriptorItem] = []
    for idx in sorted(set(parser.grade_val) | set(parser.grade_criteria) | set(parser.grade_note)):
        grade = clean_inline_text(parser.grade_val.get(idx, ""))
        desc = clean_multiline_text(parser.grade_criteria.get(idx, ""))
        note = clean_inline_text(parser.grade_note.get(idx, ""))
        if not grade and not desc and not note:
            continue
        grade_descriptors.append(GradeDescriptorItem(grade=grade, description=desc, note=note))

    readings: list[ReadingItem] = []
    for key in sorted(parser.reading_rows):
        row = parser.reading_rows[key]
        if not any(row[k] for k in ("title", "chapter", "isbn", "author")):
            continue
        readings.append(
            ReadingItem(
                reading_type=row["reading_type"],
                title=row["title"],
                chapter=row["chapter"],
                isbn=row["isbn"],
                author=row["author"],
            )
        )

    components: list[CourseComponentItem] = []
    for idx in sorted(set(parser.comp_activity) | set(parser.comp_hours)):
        activity = clean_inline_text(parser.comp_activity.get(idx, ""))
        hours_raw = clean_inline_text(parser.comp_hours.get(idx, ""))
        if not activity and not hours_raw:
            continue
        components.append(
            CourseComponentItem(
                activity=activity,
                hours_per_week=parse_optional_float(hours_raw),
                hours_text=hours_raw,
            )
        )

    plan_raw: list[TeachingPlanItem] = []
    for idx in sorted(set(parser.plan_week) | set(parser.plan_content)):
        week = clean_inline_text(parser.plan_week.get(idx, ""))
        content = clean_multiline_text(parser.plan_content.get(idx, ""))
        if not week and not content:
            continue
        plan_raw.append(TeachingPlanItem(week=week, content=content))
    teaching_plan = _sort_teaching_plan(plan_raw)

    return CourseOutline(
        code=code.code,
        title=title,
        headline=headline,
        has_outline=True,
        notice=clean_inline_text(notice),
        career=detail.career if detail is not None else "",
        units=detail.units if detail is not None else "",
        grading_basis=detail.grading_basis if detail is not None else "",
        campus=detail.campus if detail is not None else "",
        academic_group=detail.academic_group if detail is not None else "",
        academic_org=detail.academic_org if detail is not None else "",
        language=clean_inline_text(parser.scalars.get("CUSZ_OUTLIN_STU_CUSZ_LANGUAGE_CD", "")),
        description_en=description_en,
        description_zh=clean_multiline_text(
            parser.scalars.get("CUSZ_OUTLIN_STU_CUSZ_CHN_DESCRLONG", "")
        ),
        prerequisites=clean_multiline_text(
            parser.scalars.get("CUSZ_OUTLIN_STU_CUSZ_PREREQUISITES", "")
        ),
        corequisites=clean_multiline_text(
            parser.scalars.get("CUSZ_OUTLIN_STU_CUSZ_COREQUISITES", "")
        ),
        learning_outcomes=clean_multiline_text(
            parser.scalars.get("CUSZ_OUTLIN_STU_CUSZ_CRSE_OUT", "")
        ),
        syllabus=clean_multiline_text(parser.scalars.get("CUSZ_OUTLIN_STU_CUSZ_CRSE_SYLLABUS", "")),
        feedback=clean_multiline_text(parser.scalars.get("CUSZ_OUTLIN_STU_CUSZ_CRSE_FEEDBACK", "")),
        assessment=assessment,
        grade_type=clean_inline_text(parser.scalars.get("CUSZ_GRADE_TYPE_CUSZ_TYPE$0", "")),
        grade_descriptors=grade_descriptors,
        readings=readings,
        components=components,
        teaching_plan=teaching_plan,
    )


__all__ = [
    "CatalogCourseRow",
    "CatalogSubject",
    "CourseDetailInfo",
    "CourseOffering",
    "build_detail_only_outline",
    "clean_inline_text",
    "clean_multiline_text",
    "course_title_from_outline_headline",
    "extract_peoplesoft_alert",
    "extract_peoplesoft_state_num",
    "find_catalog_course_action",
    "find_catalog_subject",
    "headline_matches_course",
    "parse_catalog_courses",
    "parse_catalog_subjects",
    "parse_course_detail",
    "parse_course_offerings",
    "parse_course_outline_html",
    "parse_optional_float",
    "parse_peoplesoft_page_name",
    "select_offering_order",
    "unwrap_peoplesoft_ajax_html",
]
