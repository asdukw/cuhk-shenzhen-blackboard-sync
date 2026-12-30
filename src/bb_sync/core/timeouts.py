"""站点共用的操作时限与轮询间隔，单位由名称末尾的 MS 或 S 标明。"""

from __future__ import annotations

NAVIGATION_SHORT_MS = 20_000
NAVIGATION_MS = 30_000
NAVIGATION_SLOW_MS = 60_000

POLL_INTERVAL_MS = 300
MFA_TIMEOUT_S = 120
