"""OCTE 接口客户端。

复用 bb-sync 已经启动的 Chrome 上下文：登录态由 ADFS SSO 的 cookie 维持，
token 存在 ``localStorage.ACCESS_TOKEN`` 里（vue-cache 包装过，需要解两层 JSON）。
请求走同源的 ``page.request``，因此不需要单独处理 cookie 与代理。
"""

from __future__ import annotations

import json
from typing import Any

from playwright.sync_api import Page

from bb_sync.core.errors import BbSyncError
from bb_sync.core.output import Console

#: OCTE 站点根地址
CTE_BASE = "https://octe.cuhk.edu.cn"
_HOME_NAVIGATION_MS = 45_000
# 首页加载完成后，前端还需将 SSO 登录态写到本地存储。
_TOKEN_SETTLE_MS = 2_500

#: 前端给接口加的标记，缺失时网关会当成页面请求处理
_AJAX = {"sf_request_type": "ajax"}


class CteError(BbSyncError):
    """OCTE 交互失败。"""


class CteClient:
    """已登录浏览器上下文上的 OCTE 接口封装。"""

    def __init__(self, page: Page, console: Console) -> None:
        self._page = page
        self._console = console
        self._token: str | None = None

    # ---- 登录态 -------------------------------------------------------
    def open(self) -> None:
        """打开首页并确认登录态；未登录时抛 :class:`CteError`。"""
        self._page.goto(
            f"{CTE_BASE}/index", wait_until="domcontentloaded", timeout=_HOME_NAVIGATION_MS
        )
        self._page.wait_for_timeout(_TOKEN_SETTLE_MS)
        if "octe.cuhk.edu.cn" not in self._page.url:
            raise CteError(
                f"OCTE 需要重新登录（当前停在 {self._page.url}）",
                "先跑一次 bb-sync run --headed 通过 ADFS 登录，再重试本命令",
            )
        self._token = self._read_token()

    def _read_token(self) -> str:
        raw = self._page.evaluate("() => localStorage.getItem('ACCESS_TOKEN')")
        if not raw:
            raise CteError(
                "OCTE 未登录：localStorage 里没有 ACCESS_TOKEN", "手动打开首页完成登录后重试"
            )
        try:
            return json.loads(json.loads(raw)["v"])
        except (ValueError, KeyError, TypeError) as exc:
            raise CteError("OCTE 登录态解析失败（ACCESS_TOKEN 结构变化）") from exc

    # ---- HTTP ---------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> Any:
        if self._token is None:
            self._token = self._read_token()
        query: dict[str, str | float | bool] = dict(_AJAX)
        if params:
            query.update({k: str(v) for k, v in params.items() if v is not None})
        resp = self._page.request.fetch(
            f"{CTE_BASE}/admin-api{path}",
            method=method,
            headers={"Authorization": f"Bearer {self._token}"},
            params=query,
            data=data,
        )
        if not resp.ok:
            raise CteError(f"OCTE 接口 {path} 返回 HTTP {resp.status}")
        body = resp.json()
        if body.get("code") != 0:
            raise CteError(f"OCTE 接口 {path} 失败：{body.get('msg')}（code={body.get('code')}）")
        return body.get("data")

    def list_pending(self) -> list[dict[str, Any]]:
        """待评教课程列表。"""
        return self._request("GET", "/cte/questionnaire/get-questionnaire-list") or []

    def config_content(self, config_id: str) -> dict[str, Any]:
        """某门课的问卷配置（含题目 JSON）。"""
        data = self._request("GET", "/cte/config/get-answer-content", {"id": config_id})
        if not data:
            raise CteError(f"取不到问卷配置：configId={config_id}")
        return data

    def instructors(self, question_id: str, config_id: str) -> list[dict[str, Any]]:
        """小班/多教师课程需要逐位教师填写，先取教师名单。"""
        data = self._request(
            "GET",
            "/cte/sis-student-instructor/get-sis-instructor-list",
            {"id": question_id, "configId": config_id},
        )
        return data or []

    def submit(self, payload: dict[str, Any]) -> Any:
        return self._request("POST", "/cte/questionnaire-answer/create", data=payload)
