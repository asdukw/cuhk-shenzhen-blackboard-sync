"""SIS Shopping Cart 读写与 Enrollment Dates 查询。

购物车操作仅修改 Enrollment Shopping Cart，绝不点击最终 Enroll，也不影响已正式选上
的课程。表单提交通过当前帧 URL 发起，避免触发 PeopleSoft 页面中过期的 VPN 重写 token。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from playwright.sync_api import Error as PWError
from playwright.sync_api import Frame, Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import BbSyncError, NetworkError, NotFoundError
from bb_sync.sis.models import Cart, CartChange, CartItem
from bb_sync.sis.parsing import (
    cart_blocked_hint,
    cart_items_from_rows,
    cart_message,
    cart_message_from_html,
    cart_row_index,
    clean_text,
    extract_cart_next_action,
    extract_form_fields_from_html,
    format_sis_date,
    is_cart_success_message,
    needs_manual_cart_selection,
    pick_latest_cart_term_index,
)
from bb_sync.sis.session import SIS_HOME, SisError, SisSession

CART_INPUT = "#DERIVED_REGFRM1_CLASS_NBR"
CART_TERM_TEXT = "[id='DERIVED_REGFRM1_SSR_STDNTKEY_DESCR$5$']"
CART_TERM_ROW = "tr[id^='trSSR_DUMMY_RECV1']"
CART_TERM_RADIO = "input[type='radio'][name^='SSR_DUMMY_RECV1$sels$']"
CART_TERM_CONTINUE = "#DERIVED_SSS_SCT_SSR_PB_GO"
CART_ROW = "tr[id^='trSSR_REGFORM_VW']"
CART_ADD_ANCHOR = "a[id^='DERIVED_REGFRM1_SSR_PB_ADDTOLIST2']"
CART_DELETE_ANCHOR = "a[id^='DERIVED_REGFRM1_SSR_PB_DELETE']"
ENROLL_APPT_ROW = "tr[id^='trSTDNT_ENRL_A_VW']"
_MAX_ADD_CONFIRM_STEPS = 3


@dataclass(frozen=True)
class _CartPage:
    """购物车页面的当前状态。"""

    term_label: str
    items: list[CartItem]
    message: str


class SisCart:
    """SIS 购物车读取、加入/移出以及选课窗口查询器。"""

    def __init__(
        self,
        session: SisSession,
        *,
        on_open_class_search: Callable[[], object] | None = None,
    ) -> None:
        self._session = session
        self._on_open_class_search = on_open_class_search
        self._cart_url: str | None = None

    def cart_href(self) -> str | None:
        """在 SIS 各 frame 中查找 Shopping Cart 链接。"""
        return self._session.find_href("SSR_SSENRL_CART.GBL", include_frames=True)

    def open_cart(self) -> None:
        """登录并停在购物车页面。"""
        self._session.open(on_ready=self._on_open_class_search)
        href = self.cart_href()
        if not href:
            raise SisError(
                "SIS 页面没有找到 Shopping Cart 入口",
                "先加 --headed --keep-open 观察 SIS 首页",
            )
        self._cart_url = href
        self._session.goto(href, "SIS Shopping Cart")
        self.wait_for_cart()

    def cart_target(self) -> Page | Frame:
        """购物车既可能渲染在 TargetContent iframe 里，也可能整页替换顶层文档。"""
        frame = self._session.frame()
        if frame is not None and (
            frame.locator(CART_INPUT).count() or frame.locator(CART_TERM_TEXT).count()
        ):
            return frame
        return self._session.page

    def _select_term_if_needed(self, target: Page | Frame) -> bool:
        """多学期时 PeopleSoft 会先停在 Select Term 页；只读选中最新学期并点 Continue。"""
        if not target.locator(CART_TERM_CONTINUE).count():
            return False
        radios = target.locator(CART_TERM_RADIO)
        radio_count = radios.count()
        if radio_count <= 0:
            return False
        rows = target.eval_on_selector_all(
            CART_TERM_ROW,
            """
            rows => rows.map(row => Array.from(row.querySelectorAll('td'))
              .map(td => (td.innerText || '').trim()))
            """,
        )
        normalized_rows = (
            [row for row in rows if isinstance(row, list)] if isinstance(rows, list) else []
        )
        index, label = pick_latest_cart_term_index(normalized_rows)
        index = max(0, min(index, radio_count - 1))
        radios.nth(index).check(timeout=5000)
        if label:
            self._session.console.log(f"[sis] 购物车存在多个学期，自动进入 {label} ...")
        target.locator(CART_TERM_CONTINUE).first.click(timeout=5000)
        return True

    def _cart_timeout_hint(self) -> str:
        """超时时检查当前页是否出现明确的选课未开放提示，避免只报笼统错误。"""
        for target in (self._session.frame(), self._session.page):
            if target is None:
                continue
            try:
                body = clean_text(target.locator("body").inner_text(timeout=1000))
            except (PWTimeout, PWError) as exc:
                if is_target_closed(exc):
                    raise
                continue
            lowered = body.casefold()
            if "not eligible to enroll" in lowered or "not open for enrollment" in lowered:
                return "当前不在选课开放窗口或账号暂无可选学期；可加 --headed --keep-open 确认"
            if "select a term" in lowered:
                return "SIS 停在学期选择页未能进入购物车；可加 --headed --keep-open 观察页面"
        return "当前可能不在选课开放窗口或页面结构变化；先加 --headed --keep-open 观察页面"

    def wait_for_cart(self, timeout_ms: int = 20000) -> Page | Frame:
        """等待 Shopping Cart 页面加载完成；如遇多学期 Select Term 中间页则自动进入最新学期。"""
        term_selected = False

        def _probe() -> Page | Frame | None:
            nonlocal term_selected
            target = self.cart_target()
            if target.locator(CART_INPUT).count() or target.locator(CART_TERM_TEXT).count():
                url = getattr(target, "url", "")
                if isinstance(url, str) and url:
                    self._cart_url = url
                return target
            if not term_selected:
                for candidate in (self._session.frame(), self._session.page):
                    if candidate is not None and self._select_term_if_needed(candidate):
                        term_selected = True
                        break
            return None

        try:
            return self._session.poll(
                _probe,
                timeout_ms=timeout_ms,
                interval_ms=300,
                timeout_error=SisError(
                    "SIS 没有打开 Shopping Cart 页面",
                    "先加 --headed --keep-open 观察页面",
                ),
            )
        except SisError as exc:
            raise SisError(str(exc), self._cart_timeout_hint()) from exc

    def wait_for_form_or_appointments(self, timeout_ms: int = 15000) -> Page | Frame:
        """等待 Enrollment Dates 表格渲染完成。"""

        def _probe() -> Page | Frame | None:
            for target in (self._session.frame(), self._session.page):
                if target is None:
                    continue
                try:
                    if target.locator(ENROLL_APPT_ROW).count():
                        return target
                except (PWTimeout, PWError) as exc:
                    if is_target_closed(exc):
                        raise
            return None

        return self._session.poll(
            _probe,
            timeout_ms=timeout_ms,
            interval_ms=300,
            timeout_error=SisError(
                "SIS 没有返回 Enrollment Dates",
                "先加 --headed --keep-open 观察页面",
            ),
        )

    def enrollment_window(self) -> str:
        """读取当前选课窗口，格式化成 ``2026-09-04 09:00 - 17:00``。

        SIS 只对当前开放选课的学期返回 appointment；查不到时返回空字符串，
        提示里就不写具体日期，避免编造。浏览器断线时必须直接向上传播。
        """
        try:
            self._session.goto(SIS_HOME, "SIS 首页")
            href = self._session.find_href("SSR_SSENRL_APPT", include_frames=True)
            if not href:
                return ""
            self._session.goto(href, "SIS Enrollment Dates")
            target = self.wait_for_form_or_appointments()
            rows = target.eval_on_selector_all(
                ENROLL_APPT_ROW,
                """
                rows => rows.map(row => Array.from(row.querySelectorAll('td'))
                  .map(td => (td.innerText || '').trim()))
                """,
            )
        except (PWTimeout, PWError, BbSyncError) as exc:
            if is_target_closed(exc):
                raise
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

    def read_cart(self, target: Page | Frame | None = None) -> _CartPage:
        """解析当前购物车页面中的学期、条目与提示信息。"""
        target = target if target is not None else self.wait_for_cart()
        term = ""
        if target.locator(CART_TERM_TEXT).count():
            term = clean_text(target.locator(CART_TERM_TEXT).first.inner_text())
            term = term.split("|")[0].strip()
        rows = target.eval_on_selector_all(
            CART_ROW,
            """
            rows => rows.map(row => Array.from(row.querySelectorAll('td')).map(td => {
              const text = (td.innerText || '').trim();
              if (text) return text;
              return Array.from(td.querySelectorAll('img[alt]'))
                .map(img => (img.getAttribute('alt') || '').trim())
                .filter(Boolean)
                .join(' ');
            }))
            """,
        )
        items = cart_items_from_rows(rows if isinstance(rows, list) else [])
        body = clean_text(target.locator("body").inner_text())
        return _CartPage(term_label=term, items=items, message=cart_message(body))

    def _post_form_data(self, url: str, data: Mapping[str, str]) -> str:
        """向当前帧 URL 提交 PeopleSoft 表单数据并返回响应 HTML。"""
        if not url:
            raise SisError("SIS 表单没有提交地址", "先加 --headed --keep-open 观察页面")
        form_payload: dict[str, str | float | bool] = dict(data)
        try:
            response = self._session.page.request.post(url, form=form_payload, timeout=60000)
        except PWError as exc:
            if is_target_closed(exc):
                raise
            raise NetworkError(
                "提交 SIS 表单失败",
                "检查网络后重试；需要观察页面时加 --headed --keep-open",
            ) from exc
        if not response.ok:
            raise NetworkError(f"SIS 表单提交返回 HTTP {response.status}")
        return response.text()

    def post_form(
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
        payload = {str(key): str(value) for key, value in data.items()}
        if extra:
            payload.update(extra)
        payload["ICAction"] = ic_action
        url = getattr(target, "url", "")
        return self._post_form_data(url if isinstance(url, str) else "", payload)

    @staticmethod
    def anchor_action_id(target: Page | Frame, selector: str, fallback: str) -> str:
        """取按钮的 ICAction（按钮 id），找不到时用 fallback。"""
        try:
            if target.locator(selector).count():
                element_id = target.locator(selector).first.get_attribute("id")
                if element_id:
                    return element_id
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
        return fallback

    def reload_cart(self) -> _CartPage:
        """重新打开购物车并读取最新状态。"""
        if self._cart_url is None:
            self.open_cart()
        assert self._cart_url is not None
        self._session.goto(self._cart_url, "SIS Shopping Cart")
        return self.read_cart(self.wait_for_cart())

    def submit_cart(
        self,
        *,
        class_number: str,
        ic_action: str,
        label: str,
    ) -> _CartPage:
        """填写 class number 并提交购物车表单，必要时跟进 ``Enrollment Preferences`` 确认步。"""
        target = self.wait_for_cart()
        if target.locator(CART_INPUT).count():
            target.fill(CART_INPUT, class_number)
        raw_url = getattr(target, "url", "")
        post_url = raw_url if isinstance(raw_url, str) else ""
        html = self.post_form(target, ic_action=ic_action)
        for _ in range(_MAX_ADD_CONFIRM_STEPS):
            next_action = extract_cart_next_action(html)
            if not next_action:
                break
            step_msg = cart_message_from_html(html)
            if step_msg and not is_cart_success_message(html, step_msg):
                break
            if needs_manual_cart_selection(html):
                raise SisError(
                    f"加入 {class_number} 需要手动选择关联教学班或附加选项，无法自动确认",
                    "请加 --headed --keep-open 在 SIS 页面中手动选择后完成加入",
                )
            next_data = extract_form_fields_from_html(html)
            if not next_data:
                raise SisError(
                    f"无法解析 {class_number} 的 Enrollment Preferences 确认表单",
                    "先加 --headed --keep-open 观察页面",
                )
            next_data["ICAction"] = next_action
            html = self._post_form_data(post_url, next_data)
        else:
            if extract_cart_next_action(html):
                raise SisError(
                    f"加入 {class_number} 停留在确认页未能完成（超过 {_MAX_ADD_CONFIRM_STEPS} 步）",
                    "先加 --headed --keep-open 观察 SIS 确认页面",
                )
        page = self.reload_cart()
        message = cart_message_from_html(html) or page.message
        if message:
            if is_cart_success_message(html, message):
                self._session.console.success(f"[sis] {label}：{message}")
            else:
                self._session.console.warn(f"[sis] {label}：{message}")
        return _CartPage(term_label=page.term_label, items=page.items, message=message)

    def submit_row_action(self, fields: dict[str, str], *, ic_action: str, label: str) -> _CartPage:
        """以购物车行内的选择字段为基础提交删除动作。"""
        target = self.wait_for_cart()
        html = self.post_form(target, ic_action=ic_action, extra=fields)
        page = self.reload_cart()
        message = cart_message_from_html(html) or page.message
        if message:
            if is_cart_success_message(html, message):
                self._session.console.success(f"[sis] {label}：{message}")
            else:
                self._session.console.warn(f"[sis] {label}：{message}")
        return _CartPage(term_label=page.term_label, items=page.items, message=message)

    def cart(self) -> Cart:
        """读取购物车当前内容（只读）。"""
        self.open_cart()
        page = self.read_cart()
        return Cart(term_label=page.term_label, items=page.items)

    def add(self, class_number: str) -> CartChange:
        """把指定 class number 加入购物车。"""
        self.open_cart()
        target = self.wait_for_cart()
        page = self.submit_cart(
            class_number=class_number,
            ic_action=self.anchor_action_id(
                target,
                CART_ADD_ANCHOR,
                "DERIVED_REGFRM1_SSR_PB_ADDTOLIST2$9$",
            ),
            label=f"加入 {class_number}",
        )
        if not any(item.class_number == class_number for item in page.items) and not page.message:
            raise SisError(
                f"加入 {class_number} 未生效，且 SIS 未返回提示信息",
                "先加 --headed --keep-open 观察购物车页面确认是否需要额外确认步骤",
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
        target = self.wait_for_cart()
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
            page = self.submit_row_action(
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
            # PeopleSoft 依赖同行的隐藏伴随字段（如 P_SELECT$chk$1）判断是否勾选，必须同步置为 Y
            for field_name in list(fields):
                if "$chk$" in field_name or field_name.endswith("$chk"):
                    fields[field_name] = "Y"
            page = self.submit_row_action(
                fields,
                ic_action=self.anchor_action_id(
                    target,
                    CART_DELETE_ANCHOR,
                    "DERIVED_REGFRM1_SSR_PB_DELETE",
                ),
                label=f"移除 {class_number}",
            )
        if any(item.class_number == class_number for item in page.items):
            detail = f"：{page.message}" if page.message else ""
            raise SisError(
                f"从购物车移除 {class_number} 未生效{detail}",
                "先加 --headed --keep-open 观察购物车页面",
            )
        cart = Cart(term_label=page.term_label, items=page.items)
        return CartChange(
            action="remove",
            term_label=page.term_label,
            message=page.message,
            cart=cart,
        )


__all__ = [
    "CART_ADD_ANCHOR",
    "CART_DELETE_ANCHOR",
    "CART_INPUT",
    "CART_ROW",
    "CART_TERM_CONTINUE",
    "CART_TERM_RADIO",
    "CART_TERM_ROW",
    "CART_TERM_TEXT",
    "ENROLL_APPT_ROW",
    "SisCart",
]
