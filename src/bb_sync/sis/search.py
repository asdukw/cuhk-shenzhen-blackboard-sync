"""SIS Class Search 课程检索与详情解析编排。

通过 :class:`~bb_sync.sis.session.SisSession` 操作 Class Search 表单、等待搜索结果
并逐教学班进入 Class Detail 提取结构化课程信息。所有 Playwright 容错边界在遇到浏览器
断线（``TargetClosedError``）时一律立即向上传播。
"""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from dataclasses import dataclass

from playwright.sync_api import Error as PWError
from playwright.sync_api import Frame
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import NotFoundError, UsageError
from bb_sync.sis.models import Course, LookupResult, Meeting, Section
from bb_sync.sis.parsing import (
    CourseCode,
    SectionHeading,
    clean_text,
    course_title_from_detail,
    extract_consent,
    meetings_from_rows,
    parse_optional_int,
    parse_section_label,
    resolve_career,
    resolve_term,
)
from bb_sync.sis.session import SisError, SisSession, read_options

TERM_SELECT = "[id='CLASS_SRCH_WRK2_STRM$35$']"
SUBJECT_SELECT = "[id='SSR_CLSRCH_WRK_SUBJECT$0']"
CATALOG_INPUT = "[id='SSR_CLSRCH_WRK_CATALOG_NBR$1']"
CAREER_SELECT = "[id='SSR_CLSRCH_WRK_ACAD_CAREER$2']"
OPEN_ONLY_CHECKBOX = "[id='SSR_CLSRCH_WRK_SSR_OPEN_ONLY$3']"
SEARCH_BUTTON = "#CLASS_SRCH_WRK2_SSR_PB_CLASS_SRCH"
MODIFY_SEARCH = "#CLASS_SRCH_WRK2_SSR_PB_MODIFY"
NEW_SEARCH = "#CLASS_SRCH_WRK2_SSR_PB_NEW_SEARCH"
BACK_TO_RESULTS = "#CLASS_SRCH_WRK2_SSR_PB_BACK"
SECTION_ANCHORS = "a[id^='DERIVED_CLSRCH_SSR_CLASSNAME_LONG$']"

DETAIL_TITLE = "[id='DERIVED_CLSRCH_DESCR200']"
DETAIL_STATUS = "[id='win0divSSR_CLS_DTL_WRK_SSR_DESCRSHORT']"
DETAIL_CLASS_NUMBER = "[id='win0divSSR_CLS_DTL_WRK_CLASS_NBR']"
DETAIL_UNITS = "[id='win0divSSR_CLS_DTL_WRK_UNITS_RANGE']"
DETAIL_INSTRUCTION_MODE = "[id='win0divINSTRUCT_MODE_DESCR']"
DETAIL_GRADING = "[id='win0divGRADE_BASIS_TBL_DESCRFORMAL']"
DETAIL_CAMPUS = "[id='win0divCAMPUS_TBL_DESCR']"
DETAIL_CAPACITY = "[id='win0divSSR_CLS_DTL_WRK_ENRL_CAP']"
DETAIL_ENROLLED = "[id='win0divSSR_CLS_DTL_WRK_ENRL_TOT']"
DETAIL_AVAILABLE = "[id='win0divSSR_CLS_DTL_WRK_AVAILABLE_SEATS']"
DETAIL_WAIT_CAPACITY = "[id='win0divSSR_CLS_DTL_WRK_WAIT_CAP']"
DETAIL_WAIT_TOTAL = "[id='win0divSSR_CLS_DTL_WRK_WAIT_TOT']"
DETAIL_DESCRIPTION = "[id='DERIVED_CLSRCH_DESCRLONG']"
DETAIL_TEXTBOOK = "[id='win0divSSR_CLS_DTL_WRK_SSR_CLS_TXB_MSG']"


@dataclass(frozen=True)
class _Detail:
    title: str
    units: str
    grading_basis: str
    description: str
    textbook: str
    section: Section


def _course_pattern(code: CourseCode) -> re.Pattern[str]:
    """结果与详情可显示 ``MDS5111``、``MDS 5111`` 或 ``MDS-5111``，不能串到 ``MDS5111A``。"""
    return re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(code.subject)}[\s-]*{re.escape(code.number)}(?![A-Za-z0-9])",
        re.I,
    )


class SisSearch:
    """SIS Class Search 表单交互与课程详情抓取器。"""

    def __init__(self, session: SisSession) -> None:
        self._session = session

    def click_back_to_results(self, frame: Frame) -> bool:
        """从 Class Detail 返回搜索结果页。"""
        for selector in (BACK_TO_RESULTS, "a:has-text('View Search Results')"):
            locator = frame.locator(selector)
            if not locator.count():
                continue
            try:
                locator.first.click(timeout=5000)
                return True
            except (PWTimeout, PWError) as exc:
                if is_target_closed(exc):
                    raise
        return False

    @staticmethod
    def _advance_search_form(frame: Frame, clicked: set[str]) -> None:
        """只读导航一次只触发一个动作，旧帧上的同一按钮可能在切换期间一直可见。"""
        for selector in (BACK_TO_RESULTS, NEW_SEARCH, MODIFY_SEARCH):
            control = frame.locator(selector)
            if not control.count():
                continue
            if selector in clicked:
                return
            clicked.add(selector)
            try:
                control.first.click(timeout=5000)
            except (PWTimeout, PWError):
                # 旧帧已失效才允许替换帧接手；普通超时仍须等待，不能据此重复点击。
                if frame.is_detached():
                    clicked.discard(selector)
                raise
            return

    def wait_for_form(self, timeout_ms: int = 20000) -> Frame:
        """等待（或自动点回）Class Search 查询表单所在 iframe。"""
        deadline = time.monotonic() + timeout_ms / 1000
        clicked: set[str] = set()
        while time.monotonic() < deadline:
            frame = self._session.frame()
            if frame is not None:
                try:
                    if frame.locator(CATALOG_INPUT).count():
                        return frame
                    self._advance_search_form(frame, clicked)
                except (PWTimeout, PWError) as exc:
                    if is_target_closed(exc):
                        raise
            self._session.page.wait_for_timeout(250)
        raise SisError(
            "SIS 没有回到 Class Search 表单",
            "SIS 页面可能改版；先加 --headed --keep-open 观察",
        )

    def wait_for_results(
        self,
        code: CourseCode,
        *,
        expected: list[str] | None = None,
        timeout_ms: int = 18000,
    ) -> tuple[Frame, list[str]]:
        """同一帧内核对结果区的课程号和教学班，避免把上一门课的链接当成本课。"""
        pattern = _course_pattern(code)
        previous: list[str] | None = None
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frame = self._session.frame()
            current: list[str] | None = None
            if frame is not None:
                try:
                    snapshot = frame.eval_on_selector_all(
                        SECTION_ANCHORS,
                        """els => ({
                            body: document.body?.innerText || '',
                            labels: els.map(e => (e.innerText || '').trim())
                        })""",
                    )
                    if isinstance(snapshot, dict):
                        # 过滤条件也有课程号，不能把它用作结果列表已更新的凭据。
                        _, _, results = clean_text(str(snapshot.get("body", ""))).partition(
                            "The following classes match"
                        )
                        raw_labels = snapshot.get("labels")
                        labels = (
                            [clean_text(str(label)) for label in raw_labels]
                            if isinstance(raw_labels, list)
                            else []
                        )
                        if labels and all(labels) and pattern.search(results):
                            # 初次读取等到连续两次一致，回到列表后核对已知班次及其顺序。
                            if labels == (expected if expected is not None else previous):
                                return frame, labels
                            current = labels
                except (PWTimeout, PWError) as exc:
                    if is_target_closed(exc):
                        raise
            previous = current
            self._session.page.wait_for_timeout(300)
        if expected is not None:
            raise SisError(
                "返回搜索结果后找不到原教学班列表",
                "先加 --headed --keep-open 观察页面",
            )
        raise NotFoundError(
            f"SIS 没有返回 {code.code} 的课程结果",
            "检查 --term、--career 和课程代码；也可加 --headed --keep-open 查看页面",
        )

    def wait_for_detail(
        self,
        code: CourseCode | None = None,
        heading: SectionHeading | None = None,
        *,
        timeout_ms: int = 20000,
    ) -> Frame:
        """等待 Class Detail 页面并按需校验目标课程与班次，防止旧结果串台。"""
        pattern = _course_pattern(code) if code is not None else None
        section_re = (
            re.compile(rf"\b{re.escape(heading.section)}\b", re.I) if heading is not None else None
        )
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frame = self._session.frame()
            if frame is not None:
                try:
                    title = self._text(frame, DETAIL_TITLE)
                    if title:
                        if pattern is None or heading is None or section_re is None:
                            return frame
                        if pattern.match(title) and section_re.search(title):
                            number = self._text(frame, DETAIL_CLASS_NUMBER)
                            if not number or number == heading.class_number:
                                return frame
                except (PWTimeout, PWError) as exc:
                    if is_target_closed(exc):
                        raise
            self._session.page.wait_for_timeout(300)
        if code is not None and heading is not None:
            raise SisError(
                f"SIS 没有打开 {code.code} {heading.section} 的 Class Detail 页面",
                "先加 --headed --keep-open 观察页面",
            )
        raise SisError(
            "SIS 没有打开 Class Detail 页面",
            "先加 --headed --keep-open 观察页面",
        )

    def wait_for_sections(self, count: int, *, timeout_ms: int = 15000) -> Frame:
        """等待搜索结果列表恢复且至少包含 ``count`` 个教学班链接。"""

        def _probe() -> Frame | None:
            frame = self._session.frame()
            if frame is not None and frame.locator(SECTION_ANCHORS).count() >= count:
                return frame
            return None

        return self._session.poll(
            _probe,
            timeout_ms=timeout_ms,
            interval_ms=300,
            timeout_error=SisError(
                "返回搜索结果后找不到教学班列表",
                "先加 --headed --keep-open 观察页面",
            ),
        )

    def search(
        self,
        frame: Frame,
        *,
        term_value: str,
        career_value: str,
        code: CourseCode,
    ) -> tuple[Frame, list[str]]:
        """填写并提交 Class Search 表单，返回结果页所在 iframe 与稳定教学班标签列表。"""
        try:
            frame.select_option(TERM_SELECT, term_value)
            frame.select_option(SUBJECT_SELECT, code.subject)
            frame.select_option(CAREER_SELECT, career_value)
            open_only = frame.locator(OPEN_ONLY_CHECKBOX)
            if open_only.count() and open_only.is_checked():
                open_only.uncheck()
            frame.fill(CATALOG_INPUT, code.number)
            frame.locator(CATALOG_INPUT).press("Tab")
            self._session.page.wait_for_timeout(300)
            frame.locator(SEARCH_BUTTON).click(timeout=5000)
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
            raise SisError(
                "SIS 搜索表单提交失败",
                "先加 --headed --keep-open 观察页面；SIS 页面可能改版",
            ) from exc
        return self.wait_for_results(code)

    @staticmethod
    def _text(frame: Frame, selector: str) -> str:
        locator = frame.locator(selector)
        if not locator.count():
            return ""
        try:
            return clean_text(locator.first.inner_text(timeout=5000))
        except PWTimeout:
            return ""

    def _meetings(self, frame: Frame) -> list[Meeting]:
        rows = frame.eval_on_selector_all(
            "tr[id^='trSSR_CLSRCH_MTG']",
            """
            rows => rows
              .filter(row => /_row\\d+$/.test(row.id))
              .map(row => Array.from(row.querySelectorAll('td'))
                .map(td => (td.innerText || '').trim()))
            """,
        )
        return meetings_from_rows(rows if isinstance(rows, list) else [])

    def _read_detail(self, frame: Frame, heading: SectionHeading) -> _Detail:
        title_line = self._text(frame, DETAIL_TITLE)
        body = clean_text(frame.locator("body").inner_text())
        section = Section(
            section=heading.section,
            component=heading.component,
            class_number=self._text(frame, DETAIL_CLASS_NUMBER) or heading.class_number,
            status=self._text(frame, DETAIL_STATUS),
            campus=self._text(frame, DETAIL_CAMPUS),
            instruction_mode=self._text(frame, DETAIL_INSTRUCTION_MODE),
            capacity=parse_optional_int(self._text(frame, DETAIL_CAPACITY)),
            enrolled=parse_optional_int(self._text(frame, DETAIL_ENROLLED)),
            available_seats=parse_optional_int(self._text(frame, DETAIL_AVAILABLE)),
            waitlist_capacity=parse_optional_int(self._text(frame, DETAIL_WAIT_CAPACITY)),
            waitlist_total=parse_optional_int(self._text(frame, DETAIL_WAIT_TOTAL)),
            consent=extract_consent(body),
            meetings=self._meetings(frame),
        )
        return _Detail(
            title=course_title_from_detail(title_line, heading.section),
            units=self._text(frame, DETAIL_UNITS),
            grading_basis=self._text(frame, DETAIL_GRADING),
            description=self._text(frame, DETAIL_DESCRIPTION),
            textbook=self._text(frame, DETAIL_TEXTBOOK),
            section=section,
        )

    def lookup_course(
        self,
        *,
        term_value: str,
        career_value: str,
        code: CourseCode,
    ) -> Course:
        """查询单门课程的全部教学班详情。"""
        self._session.console.log(f"[sis] 查询 {code.code} ...")
        frame = self.wait_for_form()
        frame, labels = self.search(
            frame,
            term_value=term_value,
            career_value=career_value,
            code=code,
        )

        sections: list[Section] = []
        first_detail: _Detail | None = None
        for index, raw_label in enumerate(labels):
            try:
                heading = parse_section_label(str(raw_label))
            except ValueError as exc:
                raise SisError(
                    f"SIS 教学班标题结构异常：{raw_label!r}",
                    "先加 --headed --keep-open 观察页面",
                ) from exc
            frame.locator(SECTION_ANCHORS).nth(index).click()
            detail_frame = self.wait_for_detail(code, heading)
            detail = self._read_detail(detail_frame, heading)
            if first_detail is None:
                first_detail = detail
            sections.append(detail.section)

            if not self.click_back_to_results(detail_frame):
                raise SisError(
                    "SIS 详情页缺少返回搜索结果的入口",
                    "先加 --headed --keep-open 观察页面",
                )
            frame, _ = self.wait_for_results(code, expected=labels, timeout_ms=15000)

        if first_detail is None:
            raise NotFoundError(f"SIS 没有返回 {code.code} 的课程详情")
        return Course(
            code=code.code,
            title=first_detail.title,
            units=first_detail.units,
            grading_basis=first_detail.grading_basis,
            description=first_detail.description,
            textbook=first_detail.textbook,
            sections=sections,
        )

    def lookup(
        self,
        codes: Sequence[CourseCode],
        *,
        term: str = "current",
        career: str = "TPG",
    ) -> LookupResult:
        """按课程代码查询 SIS，返回学期、层次与每门课的详情。"""
        if not codes:
            raise UsageError("至少提供一个课程代码")
        try:
            self._session.open(on_ready=self.wait_for_form)
            frame = self.wait_for_form()
            terms = read_options(frame, TERM_SELECT)
            term_option = resolve_term(
                term, terms, selected=frame.locator(TERM_SELECT).input_value()
            )
            careers = read_options(frame, CAREER_SELECT)
            career_option = resolve_career(career, careers)
            subjects = {option.value.casefold() for option in read_options(frame, SUBJECT_SELECT)}
            for code in codes:
                if code.subject.casefold() not in subjects:
                    raise UsageError(
                        f"SIS 中没有课程科目：{code.subject}",
                        "检查课程代码前缀；课程是否属于 CUHK(SZ) SIS",
                    )

            courses = [
                self.lookup_course(
                    term_value=term_option.value,
                    career_value=career_option.value,
                    code=code,
                )
                for code in codes
            ]
            return LookupResult(
                term_code=term_option.value,
                term_label=term_option.label,
                career_code=career_option.value,
                career_label=career_option.label,
                courses=courses,
            )
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
            raise SisError(
                "SIS 页面操作失败（页面可能改版或加载超时）",
                "先加 --headed --keep-open 观察页面；仍失败时反馈页面结构",
            ) from exc


__all__ = [
    "BACK_TO_RESULTS",
    "CAREER_SELECT",
    "CATALOG_INPUT",
    "DETAIL_AVAILABLE",
    "DETAIL_CAMPUS",
    "DETAIL_CAPACITY",
    "DETAIL_CLASS_NUMBER",
    "DETAIL_DESCRIPTION",
    "DETAIL_ENROLLED",
    "DETAIL_GRADING",
    "DETAIL_INSTRUCTION_MODE",
    "DETAIL_STATUS",
    "DETAIL_TEXTBOOK",
    "DETAIL_TITLE",
    "DETAIL_UNITS",
    "DETAIL_WAIT_CAPACITY",
    "DETAIL_WAIT_TOTAL",
    "MODIFY_SEARCH",
    "NEW_SEARCH",
    "OPEN_ONLY_CHECKBOX",
    "SEARCH_BUTTON",
    "SECTION_ANCHORS",
    "SUBJECT_SELECT",
    "TERM_SELECT",
    "SisSearch",
]
