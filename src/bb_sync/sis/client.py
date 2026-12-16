"""通过学校 VPN 登录 SIS 并只读查询课程详情。

登录复用 bb-sync 的系统钥匙串凭据与隔离浏览器 profile：

1. 打开 ``vpn.cuhk.edu.cn``，如遇登录页则用已保存的学号 / 密码登录 SSL VPN；
2. 通过 VPN 打开 SIS，完成 ADFS SSO；
3. 在 Class Search 中按课程代码、学期和 career 搜索，逐教学班打开 Class Detail，
   读取学分、Grading basis、简介、上课安排、容量与选课限制。

整个过程只读取课程目录，不进入选课购物车，也不会提交或修改任何 SIS 数据。
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass

from playwright.sync_api import Error as PWError
from playwright.sync_api import Frame, Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard.models import ADFS_PASS, ADFS_USER
from bb_sync.core.errors import AuthError, BbSyncError, NetworkError, NotFoundError, UsageError
from bb_sync.core.output import Console
from bb_sync.creds import Credentials, load_credentials
from bb_sync.sis.models import Course, LookupResult, Meeting, Option, Section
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

VPN_HOME = "https://vpn.cuhk.edu.cn"
VPN_PORTAL_RE = re.compile(r".*\+CSCOE\+/portal\.html.*")
SIS_HOME = (
    "https://vpn.cuhk.edu.cn/"
    "+CSCO+0075676763663A2F2F6676662E706875782E7271682E7061++"
    "/psp/csprd/EMPLOYEE/HRMS/h/?tab=STUDENT_HOMEPAGE"
)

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


class SisError(BbSyncError):
    """SIS 页面交互或结构不符合预期。"""


@dataclass(frozen=True)
class _Detail:
    title: str
    units: str
    grading_basis: str
    description: str
    textbook: str
    section: Section


def _options(target: Page | Frame, selector: str) -> list[Option]:
    raw = target.eval_on_selector_all(
        f"{selector} option",
        """
        els => els.map(e => ({
          value: (e.value || '').trim(),
          label: (e.textContent || '').trim()
        }))
        """,
    )
    return [
        Option(
            value=str(item.get("value", "")).strip(), label=clean_text(str(item.get("label", "")))
        )
        for item in raw
        if isinstance(item, dict)
    ]


class SisClient:
    """在已启动的浏览器页面上操作 SIS 课程查询。"""

    def __init__(
        self,
        page: Page,
        console: Console,
        *,
        credentials: Credentials | None = None,
        headed: bool = False,
    ) -> None:
        self._page = page
        self._console = console
        self._credentials = credentials
        self._headed = headed
        self._opened = False

    # ---- 登录与入口 ---------------------------------------------------
    def _get_credentials(self) -> Credentials:
        if self._credentials is None:
            self._credentials = load_credentials()
        if not self._credentials.ok:
            raise AuthError(
                "缺少已保存的港中深登录凭据",
                "先运行 bb-sync auth login 录入学号和密码（密码不回显）",
            )
        return self._credentials

    def _goto(self, url: str, label: str, *, timeout: int = 60000) -> None:
        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except (PWTimeout, PWError) as exc:
            raise NetworkError(
                f"无法打开{label}",
                "检查本机网络 / 代理后重试；需要观察页面时加 --headed --keep-open",
            ) from exc

    def _login_vpn(self) -> None:
        self._console.step("[sis] 登录学校 VPN ...")
        self._goto(VPN_HOME, "学校 VPN")
        with contextlib.suppress(PWTimeout):
            self._page.wait_for_selector("#username, #unicorn_form_url", timeout=15000)
        if not self._page.locator("#username").count():
            if self._page.locator("#unicorn_form_url").count() or (
                "+CSCOE+/portal.html" in self._page.url
            ):
                return
            raise NetworkError(
                "学校 VPN 页面没有正常加载",
                "检查网络 / 代理后重试；需要观察页面时加 --headed --keep-open",
            )
        creds = self._get_credentials()
        groups = _options(self._page, "#group_list")
        preferred = next((option for option in groups if option.label == "CUHK(SZ)"), None)
        try:
            if preferred is not None:
                self._page.select_option("#group_list", preferred.value)
            self._page.fill("#username", creds.student_id)
            self._page.fill("#password_input", creds.password)
            self._page.click("input[name='Login']")
            self._page.wait_for_url(VPN_PORTAL_RE, timeout=120000 if self._headed else 20000)
        except (PWTimeout, PWError) as exc:
            raise AuthError(
                "VPN 登录失败（账号或密码可能不正确）",
                "运行 bb-sync auth status 检查凭据，或用 --headed --keep-open 观察 VPN 页面",
            ) from exc

    def _class_search_href(self) -> str | None:
        try:
            href = self._page.eval_on_selector_all(
                "a",
                "els => els.map(e => e.href || '').find(h => h.includes('CLASS_SEARCH.GBL'))",
            )
        except (PWTimeout, PWError):
            return None
        return href if isinstance(href, str) and href else None

    def _has(self, selector: str) -> bool:
        try:
            return self._page.locator(selector).count() > 0
        except (PWTimeout, PWError):
            return False

    def _wait_for_class_search_href(self, timeout_s: float) -> str | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            href = self._class_search_href()
            if href:
                return href
            self._page.wait_for_timeout(300)
        return None

    def _login_adfs(self) -> None:
        creds = self._get_credentials()
        try:
            self._page.fill(ADFS_USER, creds.student_id)
            password = self._page.locator(ADFS_PASS).first
            if not password.is_visible():
                nxt = self._page.locator("#nextButton:visible, #submitButton:visible")
                if nxt.count():
                    nxt.first.click()
                else:
                    self._page.press(ADFS_USER, "Enter")
                password.wait_for(state="visible", timeout=12000)
            self._page.fill(ADFS_PASS, creds.password)
            submit = self._page.locator(
                "#submitButton:visible, #nextButton:visible, span.submit:visible"
            )
            if submit.count():
                submit.first.click()
            else:
                self._page.press(ADFS_PASS, "Enter")
        except (PWTimeout, PWError) as exc:
            raise AuthError(
                "SIS 的 ADFS 登录没有完成",
                "运行 bb-sync auth status 检查凭据，或用 --headed --keep-open 观察登录页",
            ) from exc

    def _open_class_search(self) -> None:
        self._console.step("[sis] 进入 SIS ...")
        self._goto(SIS_HOME, "SIS")

        deadline = time.monotonic() + 20
        clicked_english = False
        login_attempted = False
        href: str | None = None
        while time.monotonic() < deadline:
            href = self._class_search_href()
            if href:
                break
            if not clicked_english and self._has("a:has-text('English')"):
                clicked_english = True
                with contextlib.suppress(PWTimeout, PWError):
                    self._page.locator("a:has-text('English')").first.click(timeout=5000)
                deadline = time.monotonic() + 20
                self._page.wait_for_timeout(800)
                continue
            if not login_attempted and self._has(ADFS_USER):
                login_attempted = True
                try:
                    self._login_adfs()
                except AuthError:
                    if not self._headed:
                        raise
                    self._console.step(
                        "[sis] 请在弹出的浏览器中完成 SIS / MFA 登录（最多 120 秒）..."
                    )
                    href = self._wait_for_class_search_href(120)
                    break
                if self._headed:
                    self._console.step("[sis] 等待 SIS 登录完成（最多 120 秒）...")
                    href = self._wait_for_class_search_href(120)
                    break
                deadline = time.monotonic() + 30
                self._page.wait_for_timeout(800)
                continue
            self._page.wait_for_timeout(300)

        if not href:
            if self._has(ADFS_USER) or self._has(ADFS_PASS):
                raise AuthError(
                    "ADFS 已填写凭据，但没有回到 SIS",
                    "确认学号 / 密码正确；仍失败时加 --headed --keep-open 查看页面",
                )
            raise SisError(
                "SIS 登录后没有找到 Class Search 入口",
                "SIS 页面可能改版；先加 --headed --keep-open 观察，再反馈给维护者",
            )

        self._goto(href, "SIS Class Search")
        self._wait_for_form()

    def open(self) -> None:
        """登录 VPN 与 SIS，并停在 Class Search 表单。"""
        if self._opened:
            return
        self._login_vpn()
        self._open_class_search()
        self._opened = True

    # ---- 页面状态 -----------------------------------------------------
    def _frame(self) -> Frame | None:
        return self._page.frame(name="TargetContent")

    def _click_back_to_results(self, frame: Frame) -> bool:
        for selector in (BACK_TO_RESULTS, "a:has-text('View Search Results')"):
            locator = frame.locator(selector)
            if not locator.count():
                continue
            with contextlib.suppress(PWTimeout, PWError):
                locator.first.click(timeout=5000)
                return True
        return False

    def _wait_for_form(self, timeout_ms: int = 20000) -> Frame:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frame = self._frame()
            if frame is not None:
                try:
                    if frame.locator(CATALOG_INPUT).count():
                        return frame
                    if frame.locator(BACK_TO_RESULTS).count() and self._click_back_to_results(
                        frame
                    ):
                        self._page.wait_for_timeout(500)
                        continue
                    if frame.locator(NEW_SEARCH).count():
                        frame.locator(NEW_SEARCH).first.click(timeout=5000)
                        self._page.wait_for_timeout(500)
                        continue
                    if frame.locator(MODIFY_SEARCH).count():
                        frame.locator(MODIFY_SEARCH).first.click(timeout=5000)
                        self._page.wait_for_timeout(500)
                        continue
                except (PWTimeout, PWError):
                    pass
            self._page.wait_for_timeout(250)
        raise SisError(
            "SIS 没有回到 Class Search 表单",
            "SIS 页面可能改版；先加 --headed --keep-open 观察",
        )

    def _wait_for_results(self, code: CourseCode, *, timeout_ms: int = 18000) -> Frame:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frame = self._frame()
            if frame is not None:
                try:
                    has_links = frame.locator(SECTION_ANCHORS).count() > 0
                    has_results = "The following classes match" in clean_text(
                        frame.locator("body").inner_text()
                    )
                    if has_links and has_results:
                        return frame
                except (PWTimeout, PWError):
                    pass
            self._page.wait_for_timeout(300)
        raise NotFoundError(
            f"SIS 没有返回 {code.code} 的课程结果",
            "检查 --term、--career 和课程代码；也可加 --headed --keep-open 查看页面",
        )

    def _wait_for_detail(self, timeout_ms: int = 20000) -> Frame:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frame = self._frame()
            if frame is not None:
                try:
                    if frame.locator(DETAIL_TITLE).count():
                        return frame
                except (PWTimeout, PWError):
                    pass
            self._page.wait_for_timeout(300)
        raise SisError(
            "SIS 没有打开 Class Detail 页面",
            "先加 --headed --keep-open 观察页面",
        )

    def _wait_for_sections(self, count: int, *, timeout_ms: int = 15000) -> Frame:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frame = self._frame()
            if frame is not None:
                try:
                    if frame.locator(SECTION_ANCHORS).count() >= count:
                        return frame
                except (PWTimeout, PWError):
                    pass
            self._page.wait_for_timeout(300)
        raise SisError(
            "返回搜索结果后找不到教学班列表",
            "先加 --headed --keep-open 观察页面",
        )

    # ---- 搜索与解析 ---------------------------------------------------
    def _search(
        self,
        frame: Frame,
        *,
        term_value: str,
        career_value: str,
        code: CourseCode,
    ) -> Frame:
        try:
            frame.select_option(TERM_SELECT, term_value)
            frame.select_option(SUBJECT_SELECT, code.subject)
            frame.select_option(CAREER_SELECT, career_value)
            open_only = frame.locator(OPEN_ONLY_CHECKBOX)
            if open_only.count() and open_only.is_checked():
                open_only.uncheck()
            frame.fill(CATALOG_INPUT, code.number)
            frame.locator(CATALOG_INPUT).press("Tab")
            self._page.wait_for_timeout(300)
            frame.locator(SEARCH_BUTTON).click(timeout=5000)
        except (PWTimeout, PWError) as exc:
            raise SisError(
                "SIS 搜索表单提交失败",
                "先加 --headed --keep-open 观察页面；SIS 页面可能改版",
            ) from exc
        self._page.wait_for_timeout(800)
        return self._wait_for_results(code)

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

    def _lookup_course(
        self,
        *,
        term_value: str,
        career_value: str,
        code: CourseCode,
    ) -> Course:
        self._console.log(f"[sis] 查询 {code.code} ...")
        frame = self._wait_for_form()
        frame = self._search(
            frame,
            term_value=term_value,
            career_value=career_value,
            code=code,
        )
        labels = frame.eval_on_selector_all(
            SECTION_ANCHORS,
            "els => els.map(e => (e.innerText || '').trim()).filter(Boolean)",
        )
        if not labels:
            raise NotFoundError(
                f"SIS 没有返回 {code.code} 的教学班",
                "检查 --term、--career 和课程代码",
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
            frame = self._wait_for_sections(index + 1)
            frame.locator(SECTION_ANCHORS).nth(index).click()
            detail = self._read_detail(self._wait_for_detail(), heading)
            if first_detail is None:
                first_detail = detail
            sections.append(detail.section)

            frame = self._frame()
            if frame is None or not self._click_back_to_results(frame):
                raise SisError(
                    "SIS 详情页缺少返回搜索结果的入口",
                    "先加 --headed --keep-open 观察页面",
                )
            self._page.wait_for_timeout(400)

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
        """按课程代码查询 SIS，返回期间、层次和每门课的详情。"""
        if not codes:
            raise UsageError("至少提供一个课程代码")
        try:
            self.open()
            frame = self._wait_for_form()
            terms = _options(frame, TERM_SELECT)
            term_option = resolve_term(
                term, terms, selected=frame.locator(TERM_SELECT).input_value()
            )
            careers = _options(frame, CAREER_SELECT)
            career_option = resolve_career(career, careers)
            subjects = {option.value.casefold() for option in _options(frame, SUBJECT_SELECT)}
            for code in codes:
                if code.subject.casefold() not in subjects:
                    raise UsageError(
                        f"SIS 中没有课程科目：{code.subject}",
                        "检查课程代码前缀；课程是否属于 CUHK(SZ) SIS",
                    )

            courses = [
                self._lookup_course(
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
            raise SisError(
                "SIS 页面操作失败（页面可能改版或加载超时）",
                "先加 --headed --keep-open 观察页面；仍失败时反馈页面结构",
            ) from exc


__all__ = ["SisClient", "SisError"]
