"""SIS Browse Catalog 与 Course Outline（课程大纲与考核方式）只读查询器。

复用 :class:`~bb_sync.sis.session.SisSession` 登录 VPN 与 SIS，直接进入
``ESTABLISH_COURSES.SSS_BROWSE_CATLG.GBL`` 后通过当前帧 ``psc`` URL 发起纯
PeopleSoft 表单 POST 完成字母切换、学科展开、课程详情与大纲读取：

- 全程只读，绝不触碰选课或购物车；
- 避开 PeopleSoft 表单 ``action`` 中可能过期的 VPN 重写 token 与跨帧竞争；
- 批量查询时按 ``(首字母, 学科)`` 复用已展开的目录状态，并按调用方原顺序返回结果；
- 所有 Playwright 容错边界遇浏览器断线（``TargetClosedError``）立即向上传播。
"""

from __future__ import annotations

from collections.abc import Sequence

from playwright.sync_api import Error as PWError
from playwright.sync_api import Frame, Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import NetworkError, NotFoundError, UsageError
from bb_sync.sis.models import CourseOutline, OutlineLookupResult
from bb_sync.sis.outline_parsing import (
    build_detail_only_outline,
    extract_peoplesoft_alert,
    extract_peoplesoft_state_num,
    find_catalog_course_action,
    find_catalog_subject,
    headline_matches_course,
    parse_course_detail,
    parse_course_offerings,
    parse_course_outline_html,
    parse_peoplesoft_page_name,
    select_offering_order,
)
from bb_sync.sis.parsing import CourseCode, extract_form_fields_from_html
from bb_sync.sis.session import SisError, SisSession

BROWSE_CATALOG_COMPONENT = "ESTABLISH_COURSES.SSS_BROWSE_CATLG.GBL"
ALPHANUM_ANCHOR_PREFIX = "DERIVED_SSS_BCC_SSR_ALPHANUM_"
CATALOG_READY_SELECTOR = "a[id^='DERIVED_SSS_BCC_SSR_ALPHANUM_']"
DETAIL_RETURN_ACTION = "DERIVED_SAA_CRS_RETURN_PB"
OFFERING_RETURN_ACTION = "DERIVED_SSS_SEL_RETURN_PB"

PAGE_BROWSE_CATALOG = "SSS_BROWSE_CATLG"
PAGE_SELECT_OFFERING = "SSS_BCC_SEL_CRSE"
PAGE_COURSE_DETAIL = "SSS_CRSE_OFFER_DTL"
PAGE_COURSE_OUTLINE = "CUSZ_CRSE_OUT_READ"


class SisOutline:
    """SIS Browse Catalog 与 Course Outline 只读抓取器。"""

    def __init__(self, session: SisSession) -> None:
        self._session = session
        self._browse_url: str | None = None
        self._form_fields: dict[str, str] = {}

    def browse_catalog_href(self) -> str | None:
        """定位 ``ESTABLISH_COURSES.SSS_BROWSE_CATLG.GBL`` 入口地址。"""
        href = self._session.find_href("SSS_BROWSE_CATLG.GBL", include_frames=True)
        if href:
            return href
        current_url = getattr(self._session.page, "url", "")
        if isinstance(current_url, str) and "/c/" in current_url:
            base = current_url.split("/c/")[0]
            return f"{base}/c/{BROWSE_CATALOG_COMPONENT}"
        return None

    def _wait_for_catalog_target(self, timeout_ms: int = 20000) -> Page | Frame:
        """等待 Browse Catalog 字母索引出现在 ``TargetContent`` 或顶层页面。"""

        def _probe() -> Page | Frame | None:
            for candidate in (self._session.frame(), self._session.page):
                if candidate is None:
                    continue
                if candidate.locator(CATALOG_READY_SELECTOR).count():
                    return candidate
            return None

        return self._session.poll(
            _probe,
            timeout_ms=timeout_ms,
            interval_ms=300,
            timeout_error=SisError(
                "SIS 没有打开 Browse Course Catalog 页面",
                "先加 --headed --keep-open 观察页面；SIS 页面可能改版",
            ),
        )

    def open_browse_catalog(self) -> tuple[str, str]:
        """登录 VPN 与 SIS 并打开 Browse Course Catalog，返回 ``(psc_url, html)``。"""
        self._session.open()
        href = self.browse_catalog_href()
        if not href:
            raise SisError(
                "SIS 页面没有找到 Browse Course Catalog 入口",
                "先加 --headed --keep-open 观察 SIS 首页",
            )
        self._browse_url = href
        self._session.console.step("[sis] 进入 Browse Course Catalog ...")
        self._session.goto(href, "SIS Browse Course Catalog")
        target = self._wait_for_catalog_target()
        psc_url = getattr(target, "url", "")
        if not isinstance(psc_url, str) or not psc_url:
            raise SisError(
                "无法读取 SIS Browse Catalog 的表单地址",
                "先加 --headed --keep-open 观察页面",
            )
        return psc_url, self._sync_form_fields(target.content())

    def _sync_form_fields(self, html: str) -> str:
        """从完整 HTML 或 PeopleSoft AJAX XML 增量响应中同步最新的会话表单状态。"""
        fields = extract_form_fields_from_html(html)
        if fields:
            self._form_fields = dict(fields)
            return html
        if self._form_fields:
            new_state = extract_peoplesoft_state_num(html)
            if new_state:
                self._form_fields["ICStateNum"] = new_state
            self._form_fields["ICAction"] = "None"
            self._form_fields["ICChanged"] = "-1"
            for key in [k for k in self._form_fields if k.startswith("CUSZ_")]:
                self._form_fields.pop(key, None)
        return html

    def _post_action(self, psc_url: str, html: str, ic_action: str) -> str:
        """基于当前页面（或已同步的 AJAX 会话状态）向 ``psc_url`` 提交 ``ICAction``。"""
        self._sync_form_fields(html)
        if not self._form_fields:
            raise SisError(
                f"无法解析 SIS Browse Catalog 表单字段（动作 {ic_action}）",
                "先加 --headed --keep-open 观察页面",
            )
        payload: dict[str, str | float | bool] = dict(self._form_fields)
        payload["ICAction"] = ic_action
        try:
            response = self._session.page.request.post(psc_url, form=payload, timeout=60000)
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
            raise NetworkError(
                "提交 SIS Browse Catalog 表单失败",
                "检查网络 / 代理后重试；需要观察页面时加 --headed --keep-open",
            ) from exc
        if not response.ok:
            raise NetworkError(f"SIS Browse Catalog 请求返回 HTTP {response.status}")
        return self._sync_form_fields(response.text())

    def _return_to_catalog(self, psc_url: str, html: str) -> str:
        """从大纲页 / 详情页 / Offering 选择页退回 Browse Course Catalog。"""
        current = html
        for _ in range(4):
            page_name = parse_peoplesoft_page_name(current)
            if page_name == PAGE_BROWSE_CATALOG:
                return current
            if page_name in {PAGE_COURSE_OUTLINE, PAGE_COURSE_DETAIL}:
                current = self._post_action(psc_url, current, DETAIL_RETURN_ACTION)
            elif page_name == PAGE_SELECT_OFFERING:
                current = self._post_action(psc_url, current, OFFERING_RETURN_ACTION)
            else:
                break
        if parse_peoplesoft_page_name(current) == PAGE_BROWSE_CATALOG:
            return current
        if self._browse_url:
            self._session.goto(self._browse_url, "SIS Browse Course Catalog")
            return self._sync_form_fields(self._wait_for_catalog_target().content())
        raise SisError(
            "未能返回 SIS Browse Course Catalog",
            "先加 --headed --keep-open 观察页面",
        )

    def _inspect_detail_and_outline(
        self,
        psc_url: str,
        detail_html: str,
        *,
        code: CourseCode,
    ) -> tuple[CourseOutline, str]:
        """在 ``SSS_CRSE_OFFER_DTL`` 页面核对课程并尝试打开 Course Outline。

        返回 ``(outline, latest_html)``，``latest_html`` 位于 ``SSS_CRSE_OFFER_DTL``
        （若打开了大纲页则已先退回详情页），方便调用方统一继续返回。
        """
        detail = parse_course_detail(detail_html)
        if detail.headline and not headline_matches_course(detail.headline, code):
            raise SisError(
                f"SIS 课程详情与目标课程不一致：期望 {code.code}，实际 {detail.headline!r}",
                "先加 --headed --keep-open 观察 Browse Catalog 页面",
            )
        if not detail.has_outline_button:
            outline = build_detail_only_outline(
                code,
                detail,
                notice="该课程详情页未提供 View Course Outline 入口",
            )
            return outline, detail_html

        out_html = self._post_action(psc_url, detail_html, detail.outline_action_id)
        if parse_peoplesoft_page_name(out_html) == PAGE_COURSE_OUTLINE:
            try:
                outline = parse_course_outline_html(out_html, code=code, detail=detail)
            except ValueError as exc:
                raise SisError(
                    str(exc),
                    "先加 --headed --keep-open 观察 Course Outline 页面",
                ) from exc
            back_detail = self._post_action(psc_url, out_html, DETAIL_RETURN_ACTION)
            return outline, back_detail

        notice = extract_peoplesoft_alert(out_html) or "SIS 未返回 Course Outline 页面"
        return build_detail_only_outline(code, detail, notice=notice), out_html

    def _fetch_single(
        self,
        psc_url: str,
        catalog_html: str,
        *,
        code: CourseCode,
        career: str,
    ) -> tuple[CourseOutline, str]:
        """在 Browse Catalog 中定位并读取单门课程的大纲，完成后退回目录页。"""
        self._session.console.log(f"[sis] 查询 {code.code} Course Outline ...")
        html = catalog_html

        subject = find_catalog_subject(html, code.subject)
        if subject is None:
            letter = code.subject[0].upper()
            html = self._post_action(psc_url, html, f"{ALPHANUM_ANCHOR_PREFIX}{letter}")
            subject = find_catalog_subject(html, code.subject)
            if subject is None:
                raise NotFoundError(
                    f"SIS 课程目录中找不到科目：{code.subject}",
                    "检查课程代码前缀是否属于 CUHK(SZ) SIS",
                )

        if not subject.expanded:
            html = self._post_action(psc_url, html, subject.action_id)
            refreshed = find_catalog_subject(html, code.subject)
            if refreshed is not None:
                subject = refreshed

        course_action = find_catalog_course_action(html, code, subject_index=subject.index)
        if course_action is None:
            raise NotFoundError(
                f"SIS 课程目录中找不到课程：{code.code}",
                "检查课程代码是否正确；也可加 --headed --keep-open 观察页面",
            )

        next_html = self._post_action(psc_url, html, course_action)
        page_name = parse_peoplesoft_page_name(next_html)

        if page_name == PAGE_SELECT_OFFERING:
            offerings = select_offering_order(
                parse_course_offerings(next_html),
                career=career,
            )
            if not offerings:
                raise SisError(
                    f"SIS 为 {code.code} 返回了空的 Select Course Offering 页面",
                    "先加 --headed --keep-open 观察页面",
                )
            fallback_outline: CourseOutline | None = None
            cur_html = next_html
            for offering in offerings:
                det_html = self._post_action(psc_url, cur_html, offering.action_id)
                if parse_peoplesoft_page_name(det_html) != PAGE_COURSE_DETAIL:
                    cur_html = self._return_to_catalog(psc_url, det_html)
                    break
                outline, back_det = self._inspect_detail_and_outline(
                    psc_url,
                    det_html,
                    code=code,
                )
                if fallback_outline is None:
                    fallback_outline = outline
                cur_html = self._post_action(psc_url, back_det, DETAIL_RETURN_ACTION)
                if outline.has_outline:
                    catalog_after = self._return_to_catalog(psc_url, cur_html)
                    return outline, catalog_after
                if parse_peoplesoft_page_name(cur_html) != PAGE_SELECT_OFFERING:
                    break
            catalog_after = self._return_to_catalog(psc_url, cur_html)
            if fallback_outline is None:
                raise SisError(
                    f"无法读取 {code.code} 的课程详情",
                    "先加 --headed --keep-open 观察页面",
                )
            return fallback_outline, catalog_after

        if page_name == PAGE_COURSE_DETAIL:
            outline, back_det = self._inspect_detail_and_outline(
                psc_url,
                next_html,
                code=code,
            )
            catalog_after = self._return_to_catalog(psc_url, back_det)
            return outline, catalog_after

        # 防御性兜底：部分特殊结构可能缺少 pt_pageinfo_win0 但已有详情 DOM
        detail = parse_course_detail(next_html)
        if detail.headline:
            outline, back_det = self._inspect_detail_and_outline(
                psc_url,
                next_html,
                code=code,
            )
            catalog_after = self._return_to_catalog(psc_url, back_det)
            return outline, catalog_after

        raise SisError(
            f"点击 {code.code} 后 SIS 返回了意外页面（Page={page_name or '未知'}）",
            "先加 --headed --keep-open 观察 Browse Catalog 页面",
        )

    def lookup(
        self,
        codes: Sequence[CourseCode],
        *,
        career: str = "",
    ) -> OutlineLookupResult:
        """批量查询课程的官方 Course Outline，结果保持调用方输入的课程顺序。"""
        if not codes:
            raise UsageError("至少提供一个课程代码", "示例：bb-sync sis outline DDA5001")
        try:
            psc_url, html = self.open_browse_catalog()
            # 按 (首字母, 学科) 分组查询以减少目录翻页与展开次数，最后按原序组装结果
            order = sorted(
                range(len(codes)),
                key=lambda i: (codes[i].subject[0], codes[i].subject, i),
            )
            results: dict[int, CourseOutline] = {}
            cached: dict[str, CourseOutline] = {}
            for idx in order:
                code = codes[idx]
                if code.code in cached:
                    results[idx] = cached[code.code]
                    continue
                outline, html = self._fetch_single(psc_url, html, code=code, career=career)
                cached[code.code] = outline
                results[idx] = outline
            return OutlineLookupResult(courses=[results[i] for i in range(len(codes))])
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
            raise SisError(
                "SIS Course Outline 查询失败（页面可能改版或加载超时）",
                "先加 --headed --keep-open 观察页面；仍失败时反馈页面结构",
            ) from exc


__all__ = [
    "ALPHANUM_ANCHOR_PREFIX",
    "BROWSE_CATALOG_COMPONENT",
    "CATALOG_READY_SELECTOR",
    "DETAIL_RETURN_ACTION",
    "OFFERING_RETURN_ACTION",
    "PAGE_BROWSE_CATALOG",
    "PAGE_COURSE_DETAIL",
    "PAGE_COURSE_OUTLINE",
    "PAGE_SELECT_OFFERING",
    "SisOutline",
]
