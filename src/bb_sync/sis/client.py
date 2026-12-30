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
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import AuthError, BbSyncError, NetworkError, NotFoundError, UsageError
from bb_sync.core.output import Console
from bb_sync.core.timeouts import MFA_TIMEOUT_S, NAVIGATION_SLOW_MS, POLL_INTERVAL_MS
from bb_sync.creds import Credentials, load_credentials
from bb_sync.sis.models import (
    Cart,
    CartChange,
    CartItem,
    Course,
    LookupResult,
    Meeting,
    Option,
    Section,
)
from bb_sync.sis.parsing import (
    CourseCode,
    SectionHeading,
    cart_blocked_hint,
    cart_items_from_rows,
    cart_message,
    cart_message_from_html,
    cart_row_index,
    clean_text,
    course_title_from_detail,
    extract_consent,
    format_sis_date,
    meetings_from_rows,
    parse_optional_int,
    parse_section_label,
    resolve_career,
    resolve_term,
)

VPN_HOME = "https://vpn.cuhk.edu.cn"
VPN_PORTAL_RE = re.compile(r".*\+CSCOE\+/portal\.html.*")
# Cisco 网关重写的 SIS 入口只用于打开首页。购物车表单使用当前帧的实际地址。
_SIS_VPN_PATH = "/+CSCO+0075676763663A2F2F6676662E706875782E7271682E7061++"
SIS_HOME = f"{VPN_HOME}{_SIS_VPN_PATH}/psp/csprd/EMPLOYEE/HRMS/h/?tab=STUDENT_HOMEPAGE"

# VPN 与 ADFS 登录。人工验证的等待上限单独计算。
_VPN_FORM_MS = 15_000
_VPN_LOGIN_MS = 20_000
_ADFS_PASSWORD_MS = 12_000
_HOME_TIMEOUT_S = 20
_LOGIN_REDIRECT_S = 30
# 切换语言和 ADFS 跳转时，原页面可能仍可见，之后再轮询实际入口。
_LOGIN_SETTLE_MS = 800

# PeopleSoft 分别控制单次交互、整页等待和轮询频率。
_ACTION_MS = 5_000
_VIEW_TIMEOUT_MS = 20_000
_RESULTS_TIMEOUT_MS = 18_000
_ROWS_TIMEOUT_MS = 15_000
_FORM_POLL_MS = 250
# 课程号失焦后的 PeopleSoft 校验没有稳定的完成标记，保留提交前的短等待。
_FIELD_SETTLE_MS = 300
_CART_POST_MS = 60_000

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

CART_INPUT = "#DERIVED_REGFRM1_CLASS_NBR"
CART_TERM_TEXT = "[id='DERIVED_REGFRM1_SSR_STDNTKEY_DESCR$5$']"
CART_ROW = "tr[id^='trSSR_REGFORM_VW']"
CART_ADD_ANCHOR = "a[id^='DERIVED_REGFRM1_SSR_PB_ADDTOLIST2']"
CART_DELETE_ANCHOR = "a[id^='DERIVED_REGFRM1_SSR_PB_DELETE']"

ENROLL_APPT_ROW = "tr[id^='trSTDNT_ENRL_A_VW']"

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


@dataclass(frozen=True)
class _CartPage:
    """购物车页面的当前状态。"""

    term_label: str
    items: list[CartItem]
    message: str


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


def _course_pattern(code: CourseCode) -> re.Pattern[str]:
    """结果与详情可显示 MDS5111、MDS 5111 或 MDS-5111，不能串到 MDS5111A。"""
    return re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(code.subject)}[\s-]*{re.escape(code.number)}(?![A-Za-z0-9])",
        re.I,
    )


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
        self._cart_url: str | None = None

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

    def _goto(self, url: str, label: str, *, timeout: int = NAVIGATION_SLOW_MS) -> None:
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
            self._page.wait_for_selector("#username, #unicorn_form_url", timeout=_VPN_FORM_MS)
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
            self._page.wait_for_url(
                VPN_PORTAL_RE, timeout=MFA_TIMEOUT_S * 1000 if self._headed else _VPN_LOGIN_MS
            )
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
            self._page.wait_for_timeout(POLL_INTERVAL_MS)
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
                password.wait_for(state="visible", timeout=_ADFS_PASSWORD_MS)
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

        deadline = time.monotonic() + _HOME_TIMEOUT_S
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
                    self._page.locator("a:has-text('English')").first.click(timeout=_ACTION_MS)
                deadline = time.monotonic() + _HOME_TIMEOUT_S
                self._page.wait_for_timeout(_LOGIN_SETTLE_MS)
                continue
            if not login_attempted and self._has(ADFS_USER):
                login_attempted = True
                try:
                    self._login_adfs()
                except AuthError:
                    if not self._headed:
                        raise
                    self._console.step(
                        f"[sis] 请在弹出的浏览器中完成 SIS / MFA 登录（最多 {MFA_TIMEOUT_S} 秒）..."
                    )
                    href = self._wait_for_class_search_href(MFA_TIMEOUT_S)
                    break
                if self._headed:
                    self._console.step(f"[sis] 等待 SIS 登录完成（最多 {MFA_TIMEOUT_S} 秒）...")
                    href = self._wait_for_class_search_href(MFA_TIMEOUT_S)
                    break
                deadline = time.monotonic() + _LOGIN_REDIRECT_S
                self._page.wait_for_timeout(_LOGIN_SETTLE_MS)
                continue
            self._page.wait_for_timeout(POLL_INTERVAL_MS)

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

    def _cart_href(self) -> str | None:
        """在 SIS 各 frame 中查找 Shopping Cart 链接。"""
        for target in (self._page, *self._page.frames):
            try:
                href = target.eval_on_selector_all(
                    "a",
                    "els => els.map(e => e.href || '').find(h => h.includes('SSR_SSENRL_CART.GBL'))",
                )
            except (PWTimeout, PWError):
                continue
            if isinstance(href, str) and href:
                return href
        return None

    def enrollment_window(self) -> str:
        """读取当前选课窗口，格式化成 ``2026-09-04 09:00 - 17:00``。

        SIS 只对当前开放选课的学期返回 appointment；查不到时返回空字符串，
        提示里就不写具体日期，避免编造。
        """
        try:
            self._goto(SIS_HOME, "SIS 首页")
            href: str | None = None
            for target in (self._page, *self._page.frames):
                try:
                    href = target.eval_on_selector_all(
                        "a",
                        "els => els.map(e => e.href || '').find(h => h.includes('SSR_SSENRL_APPT'))",
                    )
                except (PWTimeout, PWError):
                    continue
                if isinstance(href, str) and href:
                    break
                href = None
            if not href:
                return ""
            self._goto(href, "SIS Enrollment Dates")
            target = self._wait_for_form_or_appointments()
            rows = target.eval_on_selector_all(
                ENROLL_APPT_ROW,
                """
                rows => rows.map(row => Array.from(row.querySelectorAll('td'))
                  .map(td => (td.innerText || '').trim()))
                """,
            )
        except (PWTimeout, PWError, BbSyncError):
            return ""
        if not isinstance(rows, list):
            return ""
        for row in rows:
            if not isinstance(row, list) or len(row) < 3:
                continue
            begins = clean_text(str(row[1]))
            ends = clean_text(str(row[2]))
            if begins and ends:
                end_time = format_sis_date(ends).split(" ")[-1]
                if ":" not in end_time:
                    return format_sis_date(begins)
                return f"{format_sis_date(begins)} - {end_time}"
        return ""

    def _wait_for_form_or_appointments(self, timeout_ms: int = _ROWS_TIMEOUT_MS) -> Page | Frame:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            for target in (self._frame(), self._page):
                if target is None:
                    continue
                try:
                    if target.locator(ENROLL_APPT_ROW).count():
                        return target
                except (PWTimeout, PWError):
                    pass
            self._page.wait_for_timeout(POLL_INTERVAL_MS)
        raise SisError("SIS 没有返回 Enrollment Dates", "先加 --headed --keep-open 观察页面")

    def open(self) -> None:
        """登录 VPN 与 SIS，并停在 Class Search 表单。"""
        if self._opened:
            return
        self._login_vpn()
        self._open_class_search()
        self._opened = True

    def open_cart(self) -> None:
        """登录并停在购物车页面。"""
        self.open()
        href = self._cart_href()
        if not href:
            raise SisError(
                "SIS 页面没有找到 Shopping Cart 入口",
                "先加 --headed --keep-open 观察 SIS 首页",
            )
        self._cart_url = href
        self._goto(href, "SIS Shopping Cart")
        self._wait_for_cart()

    # ---- 页面状态 -----------------------------------------------------
    def _frame(self) -> Frame | None:
        return self._page.frame(name="TargetContent")

    def _cart_target(self) -> Page | Frame:
        """购物车既可能渲染在 TargetContent iframe 里，也可能整页替换顶层文档。"""
        frame = self._frame()
        if frame is not None and frame.locator(CART_INPUT).count():
            return frame
        return self._page

    def _wait_for_cart(self, timeout_ms: int = _VIEW_TIMEOUT_MS) -> Page | Frame:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            try:
                target = self._cart_target()
                if target.locator(CART_INPUT).count() or target.locator(CART_TERM_TEXT).count():
                    return target
            except (PWTimeout, PWError):
                pass
            self._page.wait_for_timeout(POLL_INTERVAL_MS)
        raise SisError(
            "SIS 没有打开 Shopping Cart 页面",
            "先加 --headed --keep-open 观察页面",
        )

    def _read_cart(self, target: Page | Frame | None = None) -> _CartPage:
        target = target if target is not None else self._wait_for_cart()
        term = ""
        if target.locator(CART_TERM_TEXT).count():
            term = clean_text(target.locator(CART_TERM_TEXT).first.inner_text())
            term = term.split("|")[0].strip()
        rows = target.eval_on_selector_all(
            CART_ROW,
            """
            rows => rows.map(row => Array.from(row.querySelectorAll('td'))
              .map(td => (td.innerText || '').trim()))
            """,
        )
        items = cart_items_from_rows(rows if isinstance(rows, list) else [])
        body = clean_text(target.locator("body").inner_text())
        return _CartPage(term_label=term, items=items, message=cart_message(body))

    def _click_back_to_results(self, frame: Frame) -> bool:
        for selector in (BACK_TO_RESULTS, "a:has-text('View Search Results')"):
            locator = frame.locator(selector)
            if not locator.count():
                continue
            try:
                locator.first.click(timeout=_ACTION_MS)
                return True
            except PWError as exc:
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
                control.first.click(timeout=_ACTION_MS)
            except PWError:
                # 旧帧已失效才允许替换帧接手。普通超时仍须等待，不能据此重复点击。
                if frame.is_detached():
                    clicked.discard(selector)
                raise
            return

    def _wait_for_form(self, timeout_ms: int = _VIEW_TIMEOUT_MS) -> Frame:
        deadline = time.monotonic() + timeout_ms / 1000
        clicked: set[str] = set()
        while time.monotonic() < deadline:
            frame = self._frame()
            if frame is not None:
                try:
                    if frame.locator(CATALOG_INPUT).count():
                        return frame
                    self._advance_search_form(frame, clicked)
                except PWError as exc:
                    if is_target_closed(exc):
                        raise
            self._page.wait_for_timeout(_FORM_POLL_MS)
        raise SisError(
            "SIS 没有回到 Class Search 表单",
            "SIS 页面可能改版；先加 --headed --keep-open 观察",
        )

    def _wait_for_results(
        self,
        code: CourseCode,
        *,
        expected: list[str] | None = None,
        timeout_ms: int = _RESULTS_TIMEOUT_MS,
    ) -> tuple[Frame, list[str]]:
        """同一帧内核对结果区的课程号和教学班，避免把上一门课的链接当成本课。"""
        pattern = _course_pattern(code)
        previous: list[str] | None = None
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frame = self._frame()
            current = None
            if frame is not None:
                try:
                    snapshot = frame.eval_on_selector_all(
                        SECTION_ANCHORS,
                        """els => ({
                            body: document.body?.innerText || '',
                            labels: els.map(e => (e.innerText || '').trim())
                        })""",
                    )
                    # 过滤条件也有课程号，不能把它用作结果列表已更新的凭据。
                    _, _, results = clean_text(snapshot["body"]).partition(
                        "The following classes match"
                    )
                    labels = [clean_text(label) for label in snapshot["labels"]]
                    if labels and all(labels) and pattern.search(results):
                        # 初次读取等到连续两次一致，回到列表后核对已知班次及其顺序。
                        if labels == (expected if expected is not None else previous):
                            return frame, labels
                        current = labels
                except PWError as exc:
                    if is_target_closed(exc):
                        raise
            previous = current
            self._page.wait_for_timeout(POLL_INTERVAL_MS)
        if expected is not None:
            raise SisError(
                "返回搜索结果后找不到原教学班列表",
                "先加 --headed --keep-open 观察页面",
            )
        raise NotFoundError(
            f"SIS 没有返回 {code.code} 的课程结果",
            "检查 --term、--career 和课程代码；也可加 --headed --keep-open 查看页面",
        )

    def _wait_for_detail(
        self, code: CourseCode, heading: SectionHeading, *, timeout_ms: int = _VIEW_TIMEOUT_MS
    ) -> Frame:
        """校验当前教学班，部分页面只有标题包含班号。"""
        pattern = _course_pattern(code)
        section = re.compile(rf"\b{re.escape(heading.section)}\b", re.I)
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frame = self._frame()
            if frame is not None:
                try:
                    title = self._text(frame, DETAIL_TITLE)
                    if pattern.match(title) and section.search(title):
                        number = self._text(frame, DETAIL_CLASS_NUMBER)
                        if not number or number == heading.class_number:
                            return frame
                except PWError as exc:
                    if is_target_closed(exc):
                        raise
            self._page.wait_for_timeout(POLL_INTERVAL_MS)
        raise SisError(
            f"SIS 没有打开 {code.code} {heading.section} 的 Class Detail 页面",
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
    ) -> tuple[Frame, list[str]]:
        try:
            frame.select_option(TERM_SELECT, term_value)
            frame.select_option(SUBJECT_SELECT, code.subject)
            frame.select_option(CAREER_SELECT, career_value)
            open_only = frame.locator(OPEN_ONLY_CHECKBOX)
            if open_only.count() and open_only.is_checked():
                open_only.uncheck()
            frame.fill(CATALOG_INPUT, code.number)
            frame.locator(CATALOG_INPUT).press("Tab")
            self._page.wait_for_timeout(_FIELD_SETTLE_MS)
            frame.locator(SEARCH_BUTTON).click(timeout=_ACTION_MS)
        except PWError as exc:
            if is_target_closed(exc):
                raise
            raise SisError(
                "SIS 搜索表单提交失败",
                "先加 --headed --keep-open 观察页面；SIS 页面可能改版",
            ) from exc
        return self._wait_for_results(code)

    @staticmethod
    def _text(frame: Frame, selector: str) -> str:
        locator = frame.locator(selector)
        if not locator.count():
            return ""
        try:
            return clean_text(locator.first.inner_text(timeout=_ACTION_MS))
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
        frame, labels = self._search(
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
            detail_frame = self._wait_for_detail(code, heading)
            detail = self._read_detail(detail_frame, heading)
            if first_detail is None:
                first_detail = detail
            sections.append(detail.section)

            if not self._click_back_to_results(detail_frame):
                raise SisError(
                    "SIS 详情页缺少返回搜索结果的入口",
                    "先加 --headed --keep-open 观察页面",
                )
            frame, _ = self._wait_for_results(code, expected=labels, timeout_ms=_ROWS_TIMEOUT_MS)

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

    # ---- 购物车 -------------------------------------------------------
    def _post_form(
        self,
        target: Page | Frame,
        *,
        ic_action: str,
        extra: dict[str, str] | None = None,
    ) -> str:
        """提交当前 PeopleSoft 表单并返回响应 HTML。

        直接点按钮会让浏览器导航到 ``form.action``，而该 action 里的 VPN 重写 token
        经常是过期的那一份，最终停在 VPN 的空占位页。用 ``page.request.post`` 以当前帧
        URL 提交同一份表单数据可以避开这个问题。
        """
        data = target.evaluate(
            """
            () => {
              const form = document.querySelector('form');
              const out = {};
              if (!form) return out;
              for (const [key, value] of new FormData(form).entries()) out[key] = String(value);
              return out;
            }
            """
        )
        if not isinstance(data, dict):
            raise SisError("无法读取 SIS 表单数据", "先加 --headed --keep-open 观察页面")
        if extra:
            data.update(extra)
        data["ICAction"] = ic_action
        url = getattr(target, "url", "")
        if not url:
            raise SisError("SIS 表单没有提交地址", "先加 --headed --keep-open 观察页面")
        try:
            response = self._page.request.post(url, form=data, timeout=_CART_POST_MS)
        except PWError as exc:
            raise NetworkError(
                "提交 SIS 表单失败",
                "检查网络后重试；需要观察页面时加 --headed --keep-open",
            ) from exc
        if not response.ok:
            raise NetworkError(f"SIS 表单提交返回 HTTP {response.status}")
        return response.text()

    @staticmethod
    def _anchor_action_id(target: Page | Frame, selector: str, fallback: str) -> str:
        """取按钮的 ICAction（按钮 id），找不到时用 fallback。"""
        try:
            if target.locator(selector).count():
                element_id = target.locator(selector).first.get_attribute("id")
                if element_id:
                    return element_id
        except (PWTimeout, PWError):
            pass
        return fallback

    def _reload_cart(self) -> _CartPage:
        """重新打开购物车并读取最新状态。"""
        if self._cart_url is None:
            self.open_cart()
        assert self._cart_url is not None
        self._goto(self._cart_url, "SIS Shopping Cart")
        return self._read_cart(self._wait_for_cart())

    def _submit_cart(
        self,
        *,
        class_number: str,
        ic_action: str,
        label: str,
    ) -> _CartPage:
        target = self._wait_for_cart()
        if target.locator(CART_INPUT).count():
            target.fill(CART_INPUT, class_number)
        html = self._post_form(target, ic_action=ic_action)
        page = self._reload_cart()
        message = cart_message_from_html(html) or page.message
        if message:
            self._console.warn(f"[sis] {label}：{message}")
        return _CartPage(term_label=page.term_label, items=page.items, message=message)

    def cart(self) -> Cart:
        """读取购物车当前内容（只读）。"""
        self.open_cart()
        page = self._read_cart()
        return Cart(term_label=page.term_label, items=page.items)

    def add(self, class_number: str) -> CartChange:
        """把指定 class number 加入购物车。"""
        self.open_cart()
        target = self._wait_for_cart()
        page = self._submit_cart(
            class_number=class_number,
            ic_action=self._anchor_action_id(
                target,
                CART_ADD_ANCHOR,
                "DERIVED_REGFRM1_SSR_PB_ADDTOLIST2$9$",
            ),
            label=f"加入 {class_number}",
        )
        window = ""
        if "not valid for this term" in page.message.casefold() or (
            "last day to enroll has passed" in page.message.casefold()
        ):
            window = self.enrollment_window()
        hint = cart_blocked_hint(
            message=page.message,
            term_label=page.term_label,
            window=window,
        )
        cart = Cart(term_label=page.term_label, items=page.items)
        return CartChange(
            action="add",
            term_label=page.term_label,
            message=page.message,
            cart=cart,
            hint=hint,
        )

    def remove(self, class_number: str) -> CartChange:
        """从购物车移除指定 class number。"""
        self.open_cart()
        target = self._wait_for_cart()
        rows = target.eval_on_selector_all(
            CART_ROW,
            """
            rows => rows.map(row =>
              Array.from(row.querySelectorAll('td')).map(td => (td.innerText || '').trim())
            )
            """,
        )
        if not isinstance(rows, list):
            rows = []
        index = cart_row_index([row for row in rows if isinstance(row, list)], class_number)
        if index is None:
            raise NotFoundError(
                f"购物车里没有 class number {class_number}",
                "先运行 bb-sync sis cart 查看当前条目",
            )
        row_state = target.evaluate(
            """
            (index) => {
              const rows = Array.from(document.querySelectorAll("tr[id^='trSSR_REGFORM_VW']"));
              const row = rows[index];
              if (!row) return null;
              const fields = {};
              const checkboxes = [];
              for (const el of row.querySelectorAll('input')) {
                if (!el.name) continue;
                if (el.type === 'checkbox') {
                  checkboxes.push(el.name);
                } else {
                  fields[el.name] = el.value;
                }
              }
              const deleteLink = Array.from(row.querySelectorAll('a[id]'))
                .map(a => a.id)
                .find(id => /DELETE/i.test(id));
              return {fields, checkboxes, deleteLink: deleteLink || ''};
            }
            """,
            index,
        )
        if not isinstance(row_state, dict):
            raise SisError(
                f"购物车行 {class_number} 的结构无法识别",
                "先加 --headed --keep-open 观察页面",
            )
        raw_fields = row_state.get("fields")
        fields = (
            {str(key): str(value) for key, value in raw_fields.items()}
            if isinstance(raw_fields, dict)
            else {}
        )
        row_delete_link = str(row_state.get("deleteLink") or "")
        if row_delete_link:
            page = self._submit_row_action(
                fields,
                ic_action=row_delete_link,
                label=f"移除 {class_number}",
            )
        else:
            raw_checkboxes = row_state.get("checkboxes")
            checkboxes = (
                [str(name) for name in raw_checkboxes] if isinstance(raw_checkboxes, list) else []
            )
            if not checkboxes:
                raise SisError(
                    f"购物车行 {class_number} 没有可用的删除控件",
                    "先加 --headed --keep-open 观察页面",
                )
            fields.update({name: "Y" for name in checkboxes})
            page = self._submit_row_action(
                fields,
                ic_action=self._anchor_action_id(
                    target,
                    CART_DELETE_ANCHOR,
                    "DERIVED_REGFRM1_SSR_PB_DELETE",
                ),
                label=f"移除 {class_number}",
            )
        cart = Cart(term_label=page.term_label, items=page.items)
        return CartChange(
            action="remove",
            term_label=page.term_label,
            message=page.message,
            cart=cart,
        )

    def _submit_row_action(
        self, fields: dict[str, str], *, ic_action: str, label: str
    ) -> _CartPage:
        """以购物车行内的选择字段为基础提交删除动作。"""
        target = self._wait_for_cart()
        html = self._post_form(target, ic_action=ic_action, extra=fields)
        page = self._reload_cart()
        message = cart_message_from_html(html) or page.message
        if message:
            self._console.warn(f"[sis] {label}：{message}")
        return _CartPage(term_label=page.term_label, items=page.items, message=message)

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
        except PWError as exc:
            if is_target_closed(exc):
                raise
            raise SisError(
                "SIS 页面操作失败（页面可能改版或加载超时）",
                "先加 --headed --keep-open 观察页面；仍失败时反馈页面结构",
            ) from exc


__all__ = ["SisClient", "SisError"]
