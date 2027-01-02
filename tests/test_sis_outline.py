"""SIS Course Outline（Browse Catalog）离线测试：纯解析、编排与 CLI 契约。"""

from __future__ import annotations

import json
from typing import Any, cast

import pytest
from playwright._impl._errors import TargetClosedError
from playwright.sync_api import Error as PWError
from playwright.sync_api import Page

from bb_sync.core.errors import NetworkError, NotFoundError, UsageError
from bb_sync.core.output import Console
from bb_sync.creds import Credentials
from bb_sync.sis.client import SisClient, SisError
from bb_sync.sis.models import (
    AssessmentItem,
    CourseComponentItem,
    CourseOutline,
    GradeDescriptorItem,
    OutlineLookupResult,
    ReadingItem,
    TeachingPlanItem,
)
from bb_sync.sis.outline import SisOutline
from bb_sync.sis.outline_parsing import (
    build_detail_only_outline,
    course_title_from_outline_headline,
    extract_peoplesoft_alert,
    extract_peoplesoft_state_num,
    find_catalog_course_action,
    find_catalog_subject,
    headline_matches_course,
    parse_catalog_courses,
    parse_catalog_subjects,
    parse_course_detail,
    parse_course_offerings,
    parse_course_outline_html,
    parse_optional_float,
    parse_peoplesoft_page_name,
    select_offering_order,
    unwrap_peoplesoft_ajax_html,
)
from bb_sync.sis.parsing import CourseCode
from bb_sync.sis.session import SisSession

# ------------------------------------------------------------------ HTML 夹具


def _form_hidden(state_num: int = 1) -> str:
    return (
        "<form id='SSS_BROWSE_CATLG' name='win0' method='post'>"
        f"<input type='hidden' name='ICStateNum' value='{state_num}' />"
        "<input type='hidden' name='ICSID' value='tok-outline' />"
        "<input type='hidden' name='ICAction' value='None' />"
    )


def _pageinfo(page_name: str) -> str:
    return (
        f"<div id='pt_pageinfo_win0' Page='{page_name}' "
        f"Component='{page_name}' Menu='ESTABLISH_COURSES' Mode='CLASSIC'></div>"
    )


def _catalog_html(
    *,
    subjects: list[tuple[int, str, bool]],
    expanded_courses: dict[int, list[tuple[int, str, str]]] | None = None,
    state_num: int = 1,
) -> str:
    """构造带多层嵌套 table/tr 的 Browse Catalog HTML。"""
    expanded_courses = expanded_courses or {}
    blocks: list[str] = []
    for idx, label, expanded in subjects:
        icon = "PS_COLLAPSE_ICN_1.gif" if expanded else "PS_EXPAND_ICN_1.gif"
        course_table = ""
        if expanded and idx in expanded_courses:
            rows_html = []
            for row_i, (title_idx, nbr, title) in enumerate(expanded_courses[idx], start=1):
                rows_html.append(
                    f"<tr id='trCOURSE_LIST${idx}_row{row_i}'>"
                    f"<td><div id='win0divCRSE_NBR${title_idx}'>"
                    f"<span id='CRSE_NBR$span${title_idx}'>{nbr}</span></div></td>"
                    f"<td><div id='win0divCRSE_TITLE${title_idx}'>"
                    f"<a id='CRSE_TITLE${title_idx}' name='CRSE_TITLE${title_idx}'>{title}</a>"
                    f"</div></td>"
                    "</tr>"
                )
            course_table = (
                "<table><tbody>"
                "<tr><th>Course Nbr</th><th>Course Title</th></tr>"
                + "".join(rows_html)
                + "</tbody></table>"
            )
        blocks.append(
            f"<div id='win0divDERIVED_SSS_BCC_GROUP_BOX_1${idx}'>"
            "<table><tbody><tr><td>外层布局 5001 干扰文本</td><td>"
            f"<a id='DERIVED_SSS_BCC_SSR_EXPAND_COLLAPS${idx}'>"
            f"<img src='/cs/csprd/cache/{icon}' alt='Expand / Collapse' /></a>"
            f"<span id='DERIVED_SSS_BCC_GROUP_BOX_1$147$$span${idx}'>{label}</span>"
            f"{course_table}"
            "</td></tr></tbody></table></div>"
        )
    return (
        "<html><body>"
        + _pageinfo("SSS_BROWSE_CATLG")
        + _form_hidden(state_num)
        + "<a id='DERIVED_SSS_BCC_SSR_ALPHANUM_D'>D</a>"
        + "<a id='DERIVED_SSS_BCC_SSR_ALPHANUM_M'>M</a>"
        + "".join(blocks)
        + "</form></body></html>"
    )


def _offerings_html(
    headline: str,
    offerings: list[tuple[str, str, str, str]],
    *,
    state_num: int = 2,
) -> str:
    rows = []
    for idx, (career, campus, group, org) in enumerate(offerings):
        rows.append(
            f"<tr id='trCRSE_OFFERINGS$0_row{idx + 1}'>"
            f"<td><a id='CAREER${idx}'>{career}</a></td>"
            f"<td><a id='CAMPUS${idx}'>{campus}</a></td>"
            f"<td><a id='ACAD_GROUP${idx}'>{group}</a></td>"
            f"<td><a id='ACAD_ORG${idx}'>{org}</a></td>"
            "</tr>"
        )
    return (
        "<html><body>"
        + _pageinfo("SSS_BCC_SEL_CRSE")
        + _form_hidden(state_num)
        + f"<span id='DERIVED_SSS_SEL_DESCR200'>{headline}</span>"
        + "<a id='DERIVED_SSS_SEL_RETURN_PB'>Return to Browse Course Catalog</a>"
        + "<table>"
        + "".join(rows)
        + "</table></form></body></html>"
    )


def _detail_html(
    headline: str,
    *,
    career: str = "Postgraduate Taught",
    units: str = "3.00",
    grading_basis: str = "Graded",
    campus: str = "Main Campus",
    academic_group: str = "School of Data Science",
    academic_org: str = "School of Data Science",
    description: str = "Catalog description.",
    has_outline_button: bool = True,
    alert_msg: str = "",
    state_num: int = 3,
) -> str:
    alert_js = ""
    if alert_msg:
        alert_js = (
            "<script>"
            "addMsg(\"<div id=msgTitle style='display:none'> Message </div>"
            f"<div id=alertmsg><span class='popupText'><br />{alert_msg}<br /></span></div>"
            "<div id=okbutton><input type='button' value='OK' /></div>\");"
            "</script>"
        )
    btn = (
        "<a id='CUSZ_SAA_DVW_SSR_RSLT_OUTCOME'>View Course Outline</a>"
        if has_outline_button
        else ""
    )
    return (
        f"<html><head>{alert_js}</head><body>"
        + _pageinfo("SSS_CRSE_OFFER_DTL")
        + _form_hidden(state_num)
        + "<a id='DERIVED_SAA_CRS_RETURN_PB'>Return to Browse Course Catalog</a>"
        + f"<span id='DERIVED_CRSECAT_DESCR200'>{headline}</span>"
        + f"<span id='SSR_CRSE_OFF_VW_ACAD_CAREER$0'>{career}</span>"
        + f"<span id='DERIVED_CRSECAT_UNITS_RANGE$0'>{units}</span>"
        + f"<span id='SSR_CRSE_OFF_VW_GRADING_BASIS$0'>{grading_basis}</span>"
        + f"<span id='CAMPUS_TBL_DESCR$0'>{campus}</span>"
        + f"<span id='ACAD_GROUP_TBL_DESCR$0'>{academic_group}</span>"
        + f"<span id='ACAD_ORG_TBL_DESCR$0'>{academic_org}</span>"
        + f"<span id='SSR_CRSE_OFF_VW_DESCRLONG$0'>{description}</span>"
        + btn
        + "</form></body></html>"
    )


def _outline_html(
    headline: str = "DDA 5001 - Machine Learning",
    *,
    assessment: list[tuple[str, str]] | None = None,
    readings_html: str | None = None,
    plan: list[tuple[str, str]] | None = None,
    state_num: int = 4,
) -> str:
    if assessment is None:
        assessment = [("Homework", "30"), ("Course Project", "30"), ("Final Exam", "40")]
    assess_rows = "".join(
        f"<span id='CUSZ_ASSESSM_CUSZ_LAM_TYPE_DESC${i}'>{comp}</span>"
        f"<span id='CUSZ_ASSESSM_LAM_WEIGHT${i}'>{w}</span>"
        for i, (comp, w) in enumerate(assessment)
    )
    if readings_html is None:
        readings_html = (
            "<span id='CUSZ_READ_TYPE_CUSZ_READING_TYPE$0'>Required Reading</span>"
            "<span id='CUSZ_READING_OT_CUSZ_TITLE1$0'>Pattern Recognition</span>"
            "<span id='CUSZ_READING_OT_CUSZ_CHAPTER_NAME$0'>Ch. 1-4</span>"
            "<span id='CUSZ_READING_OT_CUSZ_ISBN$0'>9780387310732</span>"
            "<span id='CUSZ_READING_OT_CUSZ_AUTHOR$0'>\uf0d8 C. Bishop</span>"
            "<span id='CUSZ_READ_TYPE_CUSZ_READING_TYPE$1'>Textbook</span>"
            "<span id='CUSZ_READING_CUSZ_TITLE1$0'>Deep Learning</span>"
            "<span id='CUSZ_READING_CUSZ_CHAPTER_NAME$0'></span>"
            "<span id='CUSZ_READING_CUSZ_ISBN$0'>9780262035613</span>"
            "<span id='CUSZ_READING_CUSZ_AUTHOR$0'>Goodfellow et al.</span>"
        )
    if plan is None:
        plan = [
            ("1", "Overview"),
            ("10", "Optimization"),
            ("11-13", "Deep Learning"),
            ("2", "Linear Regression"),
            ("8-9", "Clustering"),
        ]
    plan_rows = "".join(
        f"<span id='CUSZ_TEACH_PLAN_CUSZ_NUM1${i}'>{wk}</span>"
        f"<span id='CUSZ_TEACH_PLAN_CUSZ_ACTIVITYNAME${i}'>{topic}</span>"
        for i, (wk, topic) in enumerate(plan)
    )
    return (
        "<html><body>"
        + _pageinfo("CUSZ_CRSE_OUT_READ")
        + _form_hidden(state_num)
        + "<a id='DERIVED_SAA_CRS_RETURN_PB'>Return</a>"
        + f"<span id='DERIVED_CRSECAT_DESCR200'>{headline}</span>"
        + "<span id='CUSZ_OUTLIN_STU_CUSZ_LANGUAGE_CD'>English</span>"
        + "<textarea id='CUSZ_OUTLIN_STU_DESCRLONG'>Supervised and unsupervised learning.</textarea>"
        + "<textarea id='CUSZ_OUTLIN_STU_CUSZ_CHN_DESCRLONG'>监督学习与无监督学习。</textarea>"
        + "<textarea id='CUSZ_OUTLIN_STU_CUSZ_PREREQUISITES'>\uf0d8 Linear algebra\n\uf0d8 Probability</textarea>"
        + "<textarea id='CUSZ_OUTLIN_STU_CUSZ_COREQUISITES'></textarea>"
        + "<textarea id='CUSZ_OUTLIN_STU_CUSZ_CRSE_OUT'>Understand ML fundamentals.</textarea>"
        + "<textarea id='CUSZ_OUTLIN_STU_CUSZ_CRSE_SYLLABUS'>Regression, SVM, PCA, Deep Learning.</textarea>"
        + "<textarea id='CUSZ_OUTLIN_STU_CUSZ_CRSE_FEEDBACK'>Official CTE</textarea>"
        + assess_rows
        + "<span id='CUSZ_GRADE_TYPE_CUSZ_TYPE$0'>General</span>"
        + "<span id='CUSZ_GRADE_GRADE$0'>A</span>"
        + "<span id='CUSZ_GRADE_CUSZ_CRITERIA$0'>Outstanding performance.</span>"
        + "<span id='CUSZ_GRADE_DESCR254$0'>Top tier</span>"
        + readings_html
        + "<span id='CUSZ_CRSE_COMP_ACTIVITYNAME$0'>Lecture</span>"
        + "<span id='CUSZ_CRSE_COMP_CUSZ_HOURS$0'>3.0</span>"
        + "<span id='CUSZ_CRSE_COMP_ACTIVITYNAME$1'>Homework</span>"
        + "<span id='CUSZ_CRSE_COMP_CUSZ_HOURS$1'>2.0</span>"
        + plan_rows
        + "</form></body></html>"
    )


# ------------------------------------------------------------------ 纯解析测试


def test_page_name_and_alert_extraction() -> None:
    assert parse_peoplesoft_page_name(_detail_html("DDA 5001 - ML")) == "SSS_CRSE_OFFER_DTL"
    assert parse_peoplesoft_page_name(_outline_html()) == "CUSZ_CRSE_OUT_READ"
    assert parse_peoplesoft_page_name("<html></html>") == ""

    no_outline_html = _detail_html(
        "MDS 5911 - Internship Training",
        alert_msg="No Course Outline for this course currently! (30000,239)",
    )
    assert extract_peoplesoft_alert(no_outline_html) == (
        "No Course Outline for this course currently! (30000,239)"
    )
    assert extract_peoplesoft_alert("<html></html>") == ""

    # PeopleSoft AJAX XML 增量响应同样可提取 Page、ICStateNum 与 CDATA HTML
    ajax_xml = (
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<PAGE id='blank'><GENSCRIPT id='onloadScript'><![CDATA["
        "pt_pageinfo.setAttribute('Page', 'SSS_CRSE_OFFER_DTL');"
        "oDoc.win0.ICStateNum.value=149;"
        "]]></GENSCRIPT>"
        "<FIELD id='win0divPAGECONTAINER'><![CDATA["
        "<span id='DERIVED_CRSECAT_DESCR200'>DDA 5001 - Machine Learning</span>"
        "]]></FIELD></PAGE>"
    )
    assert parse_peoplesoft_page_name(ajax_xml) == "SSS_CRSE_OFFER_DTL"
    assert extract_peoplesoft_state_num(ajax_xml) == "149"
    assert "DDA 5001 - Machine Learning" in unwrap_peoplesoft_ajax_html(ajax_xml)
    assert parse_course_detail(ajax_xml).headline == "DDA 5001 - Machine Learning"


def test_parse_catalog_subjects_and_nested_table_exact_course_match() -> None:
    """嵌套表格与多学科同开时，必须按最内层 <tr> 与学科分组精确匹配课号。"""
    html = _catalog_html(
        subjects=[
            (0, "DAI - Digital and AI Literacy", False),
            (1, "DDA - Data and Decision Analytics", True),
            (3, "DMS - Decision&amp; Management Sciences", True),
        ],
        expanded_courses={
            1: [
                (0, "5000", "Intro"),
                (1, "5001", "Machine Learning"),
                (2, "5001A", "Machine Learning Honors"),
            ],
            3: [
                (3, "5001", "Management Science Foundations"),
            ],
        },
    )
    subjects = parse_catalog_subjects(html)
    assert [(s.index, s.subject, s.expanded) for s in subjects] == [
        ("0", "DAI", False),
        ("1", "DDA", True),
        ("3", "DMS", True),
    ]
    dms = find_catalog_subject(html, "dms")
    assert dms is not None
    assert dms.label == "DMS - Decision& Management Sciences"
    assert find_catalog_subject(html, "MDS") is None

    # 精确匹配 DDA5001（不被外层 <tr> 干扰、不误中 5001A、不串到 DMS5001）
    assert (
        find_catalog_course_action(html, CourseCode("DDA", "5001"), subject_index="1")
        == "CRSE_TITLE$1"
    )
    assert (
        find_catalog_course_action(html, CourseCode("DDA", "5001A"), subject_index="1")
        == "CRSE_TITLE$2"
    )
    assert (
        find_catalog_course_action(html, CourseCode("DMS", "5001"), subject_index="3")
        == "CRSE_TITLE$3"
    )
    assert find_catalog_course_action(html, CourseCode("DDA", "5002"), subject_index="1") is None


def test_parse_catalog_courses_without_crse_nbr_span_uses_direct_td_only() -> None:
    """即使没有 CRSE_NBR span，也只读取最内层 <tr> 的直接子 <td>，不被外层 <tr> 污染。"""
    nested_html = (
        "<table><tr><td>5001</td><td>"
        "<table>"
        "<tr><td>5002</td><td><a id='CRSE_TITLE$0'>Wrong Course</a></td></tr>"
        "<tr><td>5001</td><td><a id='CRSE_TITLE$1'>Right Course</a></td></tr>"
        "</table>"
        "</td></tr></table>"
    )
    rows = parse_catalog_courses(nested_html)
    assert [(r.course_number, r.action_id, r.title) for r in rows] == [
        ("5002", "CRSE_TITLE$0", "Wrong Course"),
        ("5001", "CRSE_TITLE$1", "Right Course"),
    ]
    assert find_catalog_course_action(nested_html, CourseCode("DDA", "5001")) == "CRSE_TITLE$1"


def test_offerings_parsing_and_career_selection() -> None:
    html = _offerings_html(
        "DDA5001 - Machine Learning",
        [
            ("Undergraduate", "Main Campus", "SDS", "SDS"),
            ("Postgraduate Taught", "Main Campus", "SDS", "SDS"),
        ],
    )
    offerings = parse_course_offerings(html)
    assert len(offerings) == 2
    assert offerings[0].action_id == "CAREER$0"
    assert offerings[1].career == "Postgraduate Taught"

    assert [o.action_id for o in select_offering_order(offerings, career="")] == [
        "CAREER$0",
        "CAREER$1",
    ]
    assert [o.action_id for o in select_offering_order(offerings, career="TPG")] == ["CAREER$1"]
    assert [o.action_id for o in select_offering_order(offerings, career="UG")] == ["CAREER$0"]
    with pytest.raises(NotFoundError, match="Career=RPG"):
        select_offering_order(offerings, career="RPG")


def test_headline_matching_and_title_extraction() -> None:
    code = CourseCode("MDS", "5111")
    assert headline_matches_course("MDS 5111 - Python Programming", code) is True
    assert headline_matches_course("MDS5111 - Python Programming", code) is True
    assert headline_matches_course("MDS-5111: Python Programming", code) is True
    assert headline_matches_course("MDS 5111A - Python Honors", code) is False
    assert headline_matches_course("MDS 5112 - Data Management", code) is False
    assert headline_matches_course("AMDS 5111 - Other", code) is False
    assert headline_matches_course("", code) is False

    assert course_title_from_outline_headline("MDS 5111 - Python Programming", code) == (
        "Python Programming"
    )
    assert parse_optional_float("30") == 30.0
    assert parse_optional_float("12.5%") == 12.5
    assert parse_optional_float("N/A") is None


def test_parse_course_outline_html_full_and_edge_cases() -> None:
    detail = parse_course_detail(_detail_html("DDA 5001 - Machine Learning"))
    assert detail.has_outline_button is True
    assert detail.units == "3.00"

    outline = parse_course_outline_html(
        _outline_html(),
        code=CourseCode("DDA", "5001"),
        detail=detail,
    )
    assert outline.has_outline is True
    assert outline.code == "DDA5001"
    assert outline.title == "Machine Learning"
    assert outline.language == "English"
    assert outline.units == "3.00"
    assert outline.grading_basis == "Graded"
    assert outline.prerequisites == "- Linear algebra\n- Probability"
    assert [(a.component, a.weight) for a in outline.assessment] == [
        ("Homework", 30.0),
        ("Course Project", 30.0),
        ("Final Exam", 40.0),
    ]
    assert [(r.reading_type, r.title, r.author) for r in outline.readings] == [
        ("Required Reading", "Pattern Recognition", "C. Bishop"),
        ("Textbook", "Deep Learning", "Goodfellow et al."),
    ]
    assert [(c.activity, c.hours_per_week) for c in outline.components] == [
        ("Lecture", 3.0),
        ("Homework", 2.0),
    ]
    # 数字周次按自然周次排序（2 排在 8-9、10、11-13 之前）
    assert [p.week for p in outline.teaching_plan] == ["1", "2", "8-9", "10", "11-13"]
    assert outline.grade_type == "General"
    assert outline.grade_descriptors[0].grade == "A"

    # 非数字周次保持原顺序，且空考核表（仅占位空格）返回空列表
    non_numeric = parse_course_outline_html(
        _outline_html(
            "MDS 5921 - Capstone Project (II)",
            assessment=[("", "&nbsp;"), (" ", "")],
            plan=[("DEC-JAN", "Supervisor"), ("LATE JAN", "Intro"), ("MID MAY", "Report")],
        ),
        code=CourseCode("MDS", "5921"),
    )
    assert non_numeric.assessment == []
    assert [p.week for p in non_numeric.teaching_plan] == ["DEC-JAN", "LATE JAN", "MID MAY"]

    # 单列 Reading materials 回退兼容
    single_col_readings = (
        "<span id='CUSZ_READ_TYPE_CUSZ_READING_TYPE$0'>Recommended Reading</span>"
        "<span id='CUSZ_READING_OT_DESCRLONG$0'>Campbell Biology, 5th edition</span>"
    )
    parsed_single = parse_course_outline_html(
        _outline_html(readings_html=single_col_readings),
        code=CourseCode("DDA", "5001"),
    )
    assert parsed_single.readings == [
        ReadingItem(reading_type="Recommended Reading", title="Campbell Biology, 5th edition")
    ]

    # 防串课校验：标题与目标课程代码不符必须报错
    with pytest.raises(ValueError, match="不一致"):
        parse_course_outline_html(
            _outline_html("MDS 5112 - Data Management"),
            code=CourseCode("MDS", "5111"),
        )


def test_build_detail_only_outline_without_outline_button() -> None:
    detail = parse_course_detail(
        _detail_html(
            "MDS 5911 - Internship Training",
            units="0.00",
            grading_basis="Pass/Fail",
            has_outline_button=False,
        )
    )
    assert detail.has_outline_button is False
    outline = build_detail_only_outline(
        CourseCode("MDS", "5911"),
        detail,
        notice="该课程详情页未提供 View Course Outline 入口",
    )
    assert outline.has_outline is False
    assert outline.code == "MDS5911"
    assert outline.title == "Internship Training"
    assert outline.assessment == []
    assert "未提供" in outline.notice


# ------------------------------------------------------------------ 编排与断线测试


class _FakeResponse:
    def __init__(self, text: str, *, ok: bool = True, status: int = 200) -> None:
        self._text = text
        self.ok = ok
        self.status = status

    def text(self) -> str:
        return self._text


class _FakeLocator:
    def __init__(self, count: int = 0) -> None:
        self._count = count

    def count(self) -> int:
        return self._count


class _FakeCatalogFrame:
    def __init__(self, url: str, html: str) -> None:
        self.url = url
        self._html = html

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(1 if "ALPHANUM" in selector else 0)

    def content(self) -> str:
        return self._html

    def eval_on_selector_all(self, selector: str, expression: str) -> Any:
        return None


class _ScriptedOutlinePage:
    """按 PeopleSoft ICAction 状态机响应的伪 Page，用于全离线端到端编排测试。"""

    def __init__(
        self,
        *,
        initial_html: str,
        handler: Any,
        on_post: Exception | None = None,
    ) -> None:
        self.url = (
            "https://vpn.cuhk.edu.cn/psp/csprd/EMPLOYEE/HRMS/c/SA_LEARNER_SERVICES.CLASS_SEARCH.GBL"
        )
        self._frame = _FakeCatalogFrame(
            "https://vpn.cuhk.edu.cn/psc/csprd/EMPLOYEE/HRMS/c/ESTABLISH_COURSES.SSS_BROWSE_CATLG.GBL",
            initial_html,
        )
        self.frames = [self._frame]
        self._handler = handler
        self._on_post = on_post
        self.posted_actions: list[str] = []
        self.request = self

    def frame(self, *, name: str) -> _FakeCatalogFrame | None:
        return self._frame if name == "TargetContent" else None

    def goto(self, url: str, **_: Any) -> None:
        return None

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(0)

    def eval_on_selector_all(self, selector: str, expression: str) -> Any:
        return None

    def wait_for_timeout(self, ms: int) -> None:
        return None

    def post(self, url: str, *, form: dict[str, Any], timeout: int = 60000) -> _FakeResponse:
        if self._on_post is not None:
            raise self._on_post
        action = str(form.get("ICAction", ""))
        self.posted_actions.append(action)
        return _FakeResponse(self._handler(action))


def _make_opened_session(page: Any) -> SisSession:
    session = SisSession(
        cast(Page, page),
        Console(quiet=True),
        credentials=Credentials(student_id="123456789", password="secret", source="keyring"),
    )
    session._opened = True  # noqa: SLF001
    return session


def test_sis_outline_multi_course_multi_offering_and_order_preservation() -> None:
    """覆盖多学科分组复用、多 offering 回退寻找有大纲的 offering、无大纲提示与原序输出。"""
    cat_landing = _catalog_html(subjects=[(0, "ACT - Accounting", False)])
    cat_d = _catalog_html(subjects=[(1, "DDA - Data and Decision Analytics", False)])
    cat_d_exp = _catalog_html(
        subjects=[(1, "DDA - Data and Decision Analytics", True)],
        expanded_courses={1: [(0, "5001", "Machine Learning")]},
    )
    cat_m = _catalog_html(subjects=[(5, "MDS - Data Science", False)])
    cat_m_exp = _catalog_html(
        subjects=[(5, "MDS - Data Science", True)],
        expanded_courses={
            5: [
                (0, "5111", "Python Programming"),
                (1, "5911", "Internship Training"),
            ]
        },
    )

    state = {"letter": "A", "offering_idx": 0, "on_page": "catalog", "course": ""}

    def handle(action: str) -> str:
        if action == "DERIVED_SSS_BCC_SSR_ALPHANUM_D":
            state.update(letter="D", on_page="catalog")
            return cat_d
        if action == "DERIVED_SSS_BCC_SSR_ALPHANUM_M":
            state.update(letter="M", on_page="catalog")
            return cat_m
        if action == "DERIVED_SSS_BCC_SSR_EXPAND_COLLAPS$1":
            state["on_page"] = "catalog_exp"
            return cat_d_exp
        if action == "DERIVED_SSS_BCC_SSR_EXPAND_COLLAPS$5":
            state["on_page"] = "catalog_exp"
            return cat_m_exp
        if action == "CRSE_TITLE$0" and state["letter"] == "D":
            state.update(course="DDA5001", on_page="offerings")
            return _offerings_html(
                "DDA5001 - Machine Learning",
                [
                    ("Postgraduate Taught", "Main Campus", "SDS", "SDS"),
                    ("Postgraduate Taught", "Main Campus", "SDS", "SDS"),
                ],
            )
        if action == "CAREER$0":
            state.update(offering_idx=0, on_page="detail")
            return _detail_html("DDA 5001 - Machine Learning")
        if action == "CAREER$1":
            state.update(offering_idx=1, on_page="detail")
            return _detail_html("DDA 5001 - Machine Learning")
        if action == "CRSE_TITLE$0" and state["letter"] == "M":
            state.update(course="MDS5111", on_page="detail")
            return _detail_html("MDS 5111 - Python Programming")
        if action == "CRSE_TITLE$1" and state["letter"] == "M":
            state.update(course="MDS5911", on_page="detail")
            return _detail_html("MDS 5911 - Internship Training", units="0.00")
        if action == "CUSZ_SAA_DVW_SSR_RSLT_OUTCOME":
            if state["course"] == "DDA5001" and state["offering_idx"] == 0:
                # 模拟 offering 0 无大纲，需自动尝试 offering 1
                return _detail_html(
                    "DDA 5001 - Machine Learning",
                    alert_msg="No Course Outline for this course currently! (30000,239)",
                )
            if state["course"] == "DDA5001" and state["offering_idx"] == 1:
                state["on_page"] = "outline"
                return _outline_html("DDA 5001 - Machine Learning")
            if state["course"] == "MDS5111":
                state["on_page"] = "outline"
                return _outline_html(
                    "MDS 5111 - Python Programming",
                    assessment=[("Project", "30"), ("Midterm", "30"), ("Final", "40")],
                )
            return _detail_html(
                "MDS 5911 - Internship Training",
                units="0.00",
                alert_msg="No Course Outline for this course currently! (30000,239)",
            )
        if action == "DERIVED_SAA_CRS_RETURN_PB":
            if state["on_page"] == "outline":
                state["on_page"] = "detail"
                return _detail_html(f"{state['course']} - Title")
            if state["course"] == "DDA5001":
                state["on_page"] = "offerings"
                return _offerings_html(
                    "DDA5001 - Machine Learning",
                    [
                        ("Postgraduate Taught", "Main Campus", "SDS", "SDS"),
                        ("Postgraduate Taught", "Main Campus", "SDS", "SDS"),
                    ],
                )
            state["on_page"] = "catalog_exp"
            return cat_m_exp if state["letter"] == "M" else cat_d_exp
        if action == "DERIVED_SSS_SEL_RETURN_PB":
            state["on_page"] = "catalog_exp"
            return cat_d_exp
        raise AssertionError(f"意外的 ICAction: {action}")

    page = _ScriptedOutlinePage(initial_html=cat_landing, handler=handle)
    outline_client = SisOutline(_make_opened_session(page))

    # 刻意交错顺序（MDS5911 -> DDA5001 -> MDS5111 -> DDA5001），检验返回仍保持输入顺序且缓存复用
    result = outline_client.lookup(
        [
            CourseCode("MDS", "5911"),
            CourseCode("DDA", "5001"),
            CourseCode("MDS", "5111"),
            CourseCode("DDA", "5001"),
        ]
    )
    assert [c.code for c in result.courses] == ["MDS5911", "DDA5001", "MDS5111", "DDA5001"]
    assert result.courses[0].has_outline is False
    assert "No Course Outline" in result.courses[0].notice
    assert result.courses[1].has_outline is True
    assert result.courses[1].assessment[0].component == "Homework"
    assert result.courses[2].has_outline is True
    assert result.courses[2].assessment[0].component == "Project"
    assert result.courses[3] == result.courses[1]
    # M 字母和 MDS 展开只执行了一次，不重复请求
    assert page.posted_actions.count("DERIVED_SSS_BCC_SSR_ALPHANUM_M") == 1
    assert page.posted_actions.count("DERIVED_SSS_BCC_SSR_EXPAND_COLLAPS$5") == 1


def test_sis_outline_rejects_mismatched_headline_on_detail() -> None:
    cat_m = _catalog_html(
        subjects=[(5, "MDS - Data Science", True)],
        expanded_courses={5: [(0, "5111", "Python Programming")]},
    )

    def handle(action: str) -> str:
        if action == "CRSE_TITLE$0":
            return _detail_html("MDS 5112 - Wrong Course")
        raise AssertionError(action)

    page = _ScriptedOutlinePage(initial_html=cat_m, handler=handle)
    with pytest.raises(SisError, match="不一致"):
        SisOutline(_make_opened_session(page)).lookup([CourseCode("MDS", "5111")])


def test_sis_outline_missing_button_missing_course_and_outline_mismatch() -> None:
    cat_m = _catalog_html(
        subjects=[(5, "MDS - Data Science", True)],
        expanded_courses={5: [(0, "5111", "Python Programming")]},
    )

    # 1) 详情页没有 View Course Outline 按钮时优雅降级
    def handle_no_btn(action: str) -> str:
        if action == "CRSE_TITLE$0":
            return _detail_html("MDS 5111 - Python Programming", has_outline_button=False)
        if action == "DERIVED_SAA_CRS_RETURN_PB":
            return cat_m
        raise AssertionError(action)

    res = SisOutline(
        _make_opened_session(_ScriptedOutlinePage(initial_html=cat_m, handler=handle_no_btn))
    ).lookup([CourseCode("MDS", "5111")])
    assert res.courses[0].has_outline is False
    assert "未提供" in res.courses[0].notice

    # 2) 大纲页标题与目标课号不匹配时拒绝返回（防串课）
    def handle_bad_outline(action: str) -> str:
        if action == "CRSE_TITLE$0":
            return _detail_html("MDS 5111 - Python Programming")
        if action == "CUSZ_SAA_DVW_SSR_RSLT_OUTCOME":
            return _outline_html("MDS 5112 - Wrong Outline")
        raise AssertionError(action)

    with pytest.raises(SisError, match="不一致"):
        SisOutline(
            _make_opened_session(
                _ScriptedOutlinePage(initial_html=cat_m, handler=handle_bad_outline)
            )
        ).lookup([CourseCode("MDS", "5111")])

    # 3) 科目或课号不存在时抛 NotFoundError
    with pytest.raises(NotFoundError, match="MDS9999"):
        SisOutline(
            _make_opened_session(_ScriptedOutlinePage(initial_html=cat_m, handler=lambda _: cat_m))
        ).lookup([CourseCode("MDS", "9999")])
    with pytest.raises(NotFoundError, match="ZZZ"):
        SisOutline(
            _make_opened_session(_ScriptedOutlinePage(initial_html=cat_m, handler=lambda _: cat_m))
        ).lookup([CourseCode("ZZZ", "1001")])


def test_sis_outline_carries_session_state_across_ajax_xml_return() -> None:
    """从大纲页 Return 返回 PeopleSoft AJAX XML 时，自动续传 ICStateNum 并解包目录 CDATA。"""
    cat_m = _catalog_html(
        subjects=[(5, "MDS - Data Science", True)],
        expanded_courses={
            5: [
                (0, "5111", "Python Programming"),
                (1, "5112", "Image Processing"),
            ]
        },
        state_num=10,
    )
    ajax_back_detail = (
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<PAGE id='blank'><GENSCRIPT id='onloadScript'><![CDATA["
        "pt_pageinfo.setAttribute('Page', 'SSS_CRSE_OFFER_DTL');"
        "oDoc.win0.ICStateNum.value=13;"
        "]]></GENSCRIPT></PAGE>"
    )
    ajax_back_catalog = (
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<PAGE id='blank'><GENSCRIPT id='onloadScript'><![CDATA["
        "pt_pageinfo.setAttribute('Page', 'SSS_BROWSE_CATLG');"
        "oDoc.win0.ICStateNum.value=14;"
        "]]></GENSCRIPT>"
        f"<FIELD id='win0divPAGECONTAINER'><![CDATA[{cat_m}]]></FIELD></PAGE>"
    )
    state = {"step": 0}
    seen_states: list[tuple[str, str]] = []

    class _TrackingPage(_ScriptedOutlinePage):
        def post(self, url: str, *, form: dict[str, Any], timeout: int = 60000) -> _FakeResponse:
            seen_states.append((str(form.get("ICAction", "")), str(form.get("ICStateNum", ""))))
            assert not any(
                k.startswith("CUSZ_") for k in form if form.get("ICAction") == "CRSE_TITLE$1"
            )
            return super().post(url, form=form, timeout=timeout)

    def handle(action: str) -> str:
        if action == "CRSE_TITLE$0":
            return _detail_html("MDS 5111 - Python Programming", state_num=11)
        if action == "CRSE_TITLE$1":
            return _detail_html("MDS 5112 - Image Processing", state_num=15)
        if action == "CUSZ_SAA_DVW_SSR_RSLT_OUTCOME":
            state["step"] += 1
            if state["step"] == 1:
                return _outline_html("MDS 5111 - Python Programming", state_num=12)
            return _outline_html("MDS 5112 - Image Processing", state_num=16)
        if action == "DERIVED_SAA_CRS_RETURN_PB":
            if state["step"] == 1:
                state["step"] = 2
                return ajax_back_detail
            if state["step"] == 2:
                state["step"] = 3
                return ajax_back_catalog
            return cat_m
        raise AssertionError(action)

    page = _TrackingPage(initial_html=cat_m, handler=handle)
    res = SisOutline(_make_opened_session(page)).lookup(
        [CourseCode("MDS", "5111"), CourseCode("MDS", "5112")]
    )
    assert [c.code for c in res.courses] == ["MDS5111", "MDS5112"]
    assert ("DERIVED_SAA_CRS_RETURN_PB", "13") in seen_states
    assert ("CRSE_TITLE$1", "14") in seen_states


def test_sis_outline_propagates_target_closed_and_wraps_network_error() -> None:
    cat_m = _catalog_html(subjects=[(5, "MDS - Data Science", False)])
    closed_page = _ScriptedOutlinePage(
        initial_html=cat_m,
        handler=lambda _: "",
        on_post=TargetClosedError("browser closed"),
    )
    with pytest.raises(TargetClosedError):
        SisOutline(_make_opened_session(closed_page)).lookup([CourseCode("MDS", "5111")])

    net_err_page = _ScriptedOutlinePage(
        initial_html=cat_m,
        handler=lambda _: "",
        on_post=PWError("net::ERR_RESET"),
    )
    with pytest.raises(NetworkError, match="提交 SIS Browse Catalog 表单失败"):
        SisOutline(_make_opened_session(net_err_page)).lookup([CourseCode("MDS", "5111")])

    # 空课程列表直接抛 UsageError
    with pytest.raises(UsageError, match="至少提供一个课程代码"):
        SisOutline(_make_opened_session(closed_page)).lookup([])


def test_sis_client_outline_facade_propagates_target_closed() -> None:
    from bb_sync.sis.models import Option  # noqa: F401

    class _ClosedGotoPage(_ScriptedOutlinePage):
        def goto(self, url: str, **_: Any) -> None:
            raise TargetClosedError("closed on goto")

    page = _ClosedGotoPage(initial_html="", handler=lambda _: "")
    client = SisClient(
        cast(Page, page),
        Console(quiet=True),
        credentials=Credentials(student_id="123", password="pw", source="keyring"),
    )
    with pytest.raises(TargetClosedError):
        client.outline([CourseCode("DDA", "5001")])


# ------------------------------------------------------------------ CLI 与服务层测试


def _sample_outline_result() -> OutlineLookupResult:
    return OutlineLookupResult(
        courses=[
            CourseOutline(
                code="DDA5001",
                title="Machine Learning",
                headline="DDA 5001 - Machine Learning",
                has_outline=True,
                career="Postgraduate Taught",
                units="3.00",
                grading_basis="Graded",
                campus="Main Campus",
                academic_group="School of Data Science",
                academic_org="School of Data Science",
                language="English",
                description_en="Intro to machine learning.",
                prerequisites="Linear algebra, probability",
                syllabus="Linear regression, SVM, PCA, deep learning.",
                assessment=[
                    AssessmentItem(component="Homework", weight=30.0, weight_text="30"),
                    AssessmentItem(component="Course Project", weight=30.0, weight_text="30"),
                    AssessmentItem(component="Final Exam", weight=40.0, weight_text="40"),
                ],
                grade_type="General",
                grade_descriptors=[
                    GradeDescriptorItem(grade="A", description="Outstanding performance.")
                ],
                readings=[
                    ReadingItem(
                        reading_type="Recommended Reading",
                        title="Probabilistic Machine Learning",
                        isbn="9780262369305",
                        author="K. Murphy",
                    )
                ],
                components=[
                    CourseComponentItem(activity="Lecture", hours_per_week=3.0, hours_text="3.0"),
                    CourseComponentItem(activity="Homework", hours_per_week=2.0, hours_text="2.0"),
                ],
                teaching_plan=[TeachingPlanItem(week="1", content="Overview")],
            ),
            CourseOutline(
                code="MDS5911",
                title="Internship Training",
                headline="MDS 5911 - Internship Training",
                has_outline=False,
                notice="No Course Outline for this course currently! (30000,239)",
                career="Postgraduate Taught",
                units="0.00",
                grading_basis="Pass/Fail",
                campus="Main Campus",
                academic_group="School of Data Science",
            ),
        ]
    )


def test_sis_outline_help_and_validation(cli) -> None:
    group = cli(["sis", "--help"])
    assert group.exit_code == 0
    assert "outline" in group.stdout

    help_res = cli(["sis", "outline", "--help"])
    assert help_res.exit_code == 0
    assert "--career" in help_res.stdout
    assert "--headed" in help_res.stdout
    assert "--keep-open" in help_res.stdout

    bad = cli(["sis", "outline", "invalid-code"])
    assert bad.exit_code == 2
    assert bad.stdout == ""
    assert "课程代码格式不正确" in bad.stderr


def test_sis_outline_json_output(cli, monkeypatch) -> None:
    from bb_sync.commands import sis as sis_cmd

    calls: dict[str, object] = {}

    def fake_outline(
        codes,
        *,
        career: str,
        console,
        headed: bool,
        keep_open: bool,
    ) -> OutlineLookupResult:
        calls.update(
            codes=[c.code for c in codes],
            career=career,
            headed=headed,
            keep_open=keep_open,
            json_mode=console.json_mode,
        )
        return _sample_outline_result()

    monkeypatch.setattr(sis_cmd, "_outline", fake_outline)
    res = cli(["--json", "--quiet", "sis", "outline", "dda-5001", "MDS 5911", "--career", "TPG"])
    assert res.exit_code == 0
    assert res.stderr == ""
    payload = json.loads(res.stdout)
    assert payload["count"] == 2
    assert payload["courses"][0]["code"] == "DDA5001"
    assert payload["courses"][0]["has_outline"] is True
    assert payload["courses"][0]["assessment"][0] == {
        "component": "Homework",
        "weight": 30.0,
        "weight_text": "30",
    }
    assert payload["courses"][1]["code"] == "MDS5911"
    assert payload["courses"][1]["has_outline"] is False
    assert calls == {
        "codes": ["DDA5001", "MDS5911"],
        "career": "TPG",
        "headed": False,
        "keep_open": False,
        "json_mode": True,
    }


def test_sis_outline_human_output(cli, monkeypatch) -> None:
    from bb_sync.commands import sis as sis_cmd

    monkeypatch.setattr(sis_cmd, "_outline", lambda *a, **k: _sample_outline_result())
    res = cli(["sis", "outline", "DDA5001", "MDS5911"])
    assert res.exit_code == 0
    assert "DDA5001  Machine Learning" in res.stdout
    assert "授课语言：English" in res.stdout
    assert "先修课：Linear algebra, probability" in res.stdout
    assert "- Homework: 30%" in res.stdout
    assert "- Course Project: 30%" in res.stdout
    assert "- Final Exam: 40%" in res.stdout
    assert "Blackboard Course Outline 为准" in res.stdout
    assert "Lecture 3h/周 | Homework 2h/周" in res.stdout
    assert "MDS5911  Internship Training" in res.stdout
    assert "SIS 暂无官方 Course Outline" in res.stdout

    # 有大纲但 Assessment Scheme 为空时明确显示“（未填写）”
    empty_assess = OutlineLookupResult(
        courses=[
            CourseOutline(
                code="MDS5020",
                title="Empty Assessment",
                has_outline=True,
                language="English",
                assessment=[],
            )
        ]
    )
    monkeypatch.setattr(sis_cmd, "_outline", lambda *a, **k: empty_assess)
    empty_res = cli(["sis", "outline", "MDS5020"])
    assert empty_res.exit_code == 0
    assert "考核方式（Assessment Scheme）：（未填写）" in empty_res.stdout


def test_sis_service_lookup_outlines_uses_open_page(monkeypatch) -> None:
    from bb_sync.sis import service as sis_service

    events: list[str] = []
    fake_page = object()

    class _PageCtx:
        def __enter__(self) -> object:
            events.append("enter")
            return fake_page

        def __exit__(self, *exc: object) -> bool:
            events.append("exit")
            return False

    class _FakeClient:
        def __init__(self, page: object, console: Console, *, headed: bool) -> None:
            assert page is fake_page
            assert headed is True

        def outline(self, codes, *, career: str) -> OutlineLookupResult:
            events.append(f"outline:{[c.code for c in codes]}:{career}")
            return _sample_outline_result()

    monkeypatch.setattr(sis_service.launcher, "open_page", lambda *a, **k: _PageCtx())
    monkeypatch.setattr(sis_service, "SisClient", _FakeClient)

    result = sis_service.lookup_outlines(
        [CourseCode("DDA", "5001")],
        career="TPG",
        console=Console(quiet=True),
        headed=True,
        keep_open=False,
    )
    assert len(result.courses) == 2
    assert events == ["enter", "outline:['DDA5001']:TPG", "exit"]
