"""Blackboard 抓取的兼容入口。编排层通过本模块查找各项操作。

Blackboard 经典版的几个关键事实（实测结论，勿轻易改动）:

- 课程列表从门户的 My Courses 模块取，解析 DOM 中的 launcher 链接参数，
  避免受参数顺序和 HTML 实体编码影响
- 课程首页 launcher 会跳到 ``modulepage/view``，左菜单里 ``listContent.jsp`` 才是
  真实内容区；``launchLink.jsp`` 是讨论区/工具，不抓
- 附件一律是 ``bbcswebdav`` 链接
- 公告一次抓「我的公告」全局页（``method=search&context=mybb&viewChoice=3``），
  每条带 ``Posted to:`` 课程信息，再按课程分发；不再逐门访问 ``viewChoice=2``
"""

from __future__ import annotations

from bb_sync.blackboard.announcement_tasks import (
    parse_announcement_date,
    parse_announcement_due_items,
)
from bb_sync.blackboard.announcements import (
    announcement_keys,
    build_announcements_markdown,
    group_announcement_entries,
    scrape_announcement_entries,
    write_announcements,
)
from bb_sync.blackboard.content import collect_menu_links, find_files
from bb_sync.blackboard.content_text import body_evidence as body_evidence
from bb_sync.blackboard.content_text import (
    categorize,
    content_id,
    match_category,
    parse_due_date,
    sanitize_filename,
)
from bb_sync.blackboard.page_state import list_snapshot as list_snapshot
from bb_sync.blackboard.portal import make_slug, scrape_courses
from bb_sync.blackboard.todos import IncompleteDueError, parse_due_entries, scrape_due_items

__all__ = [
    "IncompleteDueError",
    "announcement_keys",
    "categorize",
    "build_announcements_markdown",
    "collect_menu_links",
    "content_id",
    "find_files",
    "group_announcement_entries",
    "make_slug",
    "match_category",
    "parse_announcement_date",
    "parse_announcement_due_items",
    "parse_due_date",
    "parse_due_entries",
    "sanitize_filename",
    "scrape_announcement_entries",
    "scrape_courses",
    "scrape_due_items",
    "write_announcements",
]
