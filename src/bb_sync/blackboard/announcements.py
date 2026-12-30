"""一次抓取「我的公告」全局页，核对列表完整性，按课程分发并写入公告。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator
from functools import lru_cache
from pathlib import Path
from typing import TypedDict

from playwright.sync_api import Page

from bb_sync.blackboard.announcement_tasks import announcement_evidence
from bb_sync.blackboard.announcement_text import clean_announcement_text, plain_announcement_text
from bb_sync.blackboard.models import ANNOUNCEMENT_URL, Course
from bb_sync.blackboard.page_state import check_module_location, snapshot_script, wait_for_content
from bb_sync.blackboard.retry import (
    LIST_SNAPSHOT_ATTEMPTS,
    TransientReadError,
    http_error,
    read_coverage,
    stable_view,
)
from bb_sync.core.output import Console
from bb_sync.core.timeouts import NAVIGATION_SHORT_MS

_ANNOUNCEMENT_LIST_TIMEOUT_MS = 1_000


def build_announcements_markdown(course_title: str, entries: list[dict[str, str]]) -> str:
    """把结构化公告条目渲染为 ``announcements.md`` 内容。"""
    lines = [f"# {course_title} — 公告", ""]
    for entry in entries:
        title = clean_announcement_text(entry.get("title", "")).replace("\n", " ") or "(无标题)"
        posted_on = clean_announcement_text(entry.get("posted_on", "")).replace("\n", " ")
        body = clean_announcement_text(entry.get("body_markdown") or entry.get("body", ""))
        posted_by = clean_announcement_text(entry.get("posted_by", ""))

        lines.extend([f"## {title}", ""])
        if posted_on:
            lines.extend([f"> {posted_on}", ""])
        if body:
            lines.extend([body, ""])
        if posted_by:
            lines.extend([f"> {posted_by.replace(chr(10), chr(10) + '> ')}", ""])
    return "\n".join(lines).rstrip() + "\n"


_ANNOUNCEMENT_COURSE_CODE_RE = re.compile(r"[A-Z]{3,4}\d{4}[A-Z]?")


class _PendingAnnouncements(TypedDict):
    entries: list[dict[str, str]]
    expected: int


def announcement_keys(
    entries: list[dict[str, str]], *, evidence_for: Callable[[str], tuple[str, ...]] | None = None
) -> Iterator[tuple[str, ...]]:
    """同名公告可重复。允许正文稍后出现或改期，已加载的正文不能再变空。"""
    for entry in entries:
        yield ("row",)
        target = _announcement_target_key(_posted_to(entry))
        if not target:
            continue
        title = " ".join((entry.get("title") or "").split())
        posted = " ".join((entry.get("posted_on") or "").split())
        body = (entry.get("body_markdown") or entry.get("body") or "").strip()
        identities: list[tuple[str, ...]] = [(target,)]
        if title:
            identities.append((target, title))
        if posted:
            identities.append((target, "posted", posted))
            if title:
                identities.append((target, "title", title, posted))
        # 只有同一次页面读取和局部重试共用这些线索。独立复查允许明确改期或取消。
        evidence = evidence_for(body) if evidence_for and body else ()
        for key in identities:
            yield ("notice", *key)
            if body:
                yield ("body", *key)
                for signal in evidence:
                    yield ("evidence", signal, *key)


def scrape_announcement_entries(page: Page) -> list[dict[str, str]]:
    """抓取「我的公告」全局页的结构化条目（不落盘；失败抛异常，由调用方处理）。"""
    resp = page.goto(ANNOUNCEMENT_URL, wait_until="domcontentloaded", timeout=NAVIGATION_SHORT_MS)
    check_module_location(page)
    if resp and resp.status >= 400:
        raise http_error(resp.status)
    settled = wait_for_content(
        page, "#announcementList > li", _ANNOUNCEMENT_LIST_TIMEOUT_MS, settle_ms=0
    )
    # 经典版公告页的 li 本身没有 announcement class；唯一可靠的容器是列表本身。
    script = snapshot_script("announcement_entries.js")
    tracker = read_coverage()
    problem = ""

    # 缓存限于本次抓取，独立复查允许公告改期或取消。
    evidence_for = lru_cache(maxsize=256)(announcement_evidence)

    def read() -> list[dict[str, str]] | None:
        nonlocal problem
        entries: list[dict[str, str]] | _PendingAnnouncements | None = page.eval_on_selector_all(
            "#announcementList > li", script
        )
        check_module_location(page)
        if isinstance(entries, dict):
            keys = Counter(announcement_keys(entries["entries"], evidence_for=evidence_for))
            keys[("row",)] = max(keys[("row",)], entries["expected"])
            tracker.covers(keys)
            entries = None
        if entries is None:
            problem = "公告模块未就绪，无法确认公告列表是否完整"
            return None
        if not tracker.covers(announcement_keys(entries, evidence_for=evidence_for)):
            problem = "刷新时部分公告或正文消失"
            return None
        if any(not e["title"] and not e["body_markdown"] for e in entries):
            problem = "公告行缺少标题和正文"
            return None
        if any(not _posted_to(e) for e in entries):
            problem = "公告缺少投递目标，无法核对所属课程"
            return None
        problem = ""
        return entries

    try:
        return stable_view(page, read, settled, attempts=LIST_SNAPSHOT_ATTEMPTS)
    except TransientReadError as exc:
        raise TransientReadError(problem or "公告内容持续变化，无法确认读取完整") from exc


def _posted_to(entry: dict[str, str]) -> str:
    """取公告的投递目标：优先独立字段，旧形态则从 ``Posted to:`` 行兜底提取。"""
    value = str(entry.get("posted_to") or "").strip()
    if value:
        return value
    for line in str(entry.get("posted_by") or "").splitlines():
        text = line.strip()
        if text.casefold().startswith("posted to:"):
            return text.split(":", 1)[1].strip()
    return ""


def _announcement_target_key(text: str) -> str:
    """公告页与课程列表的标题比较键：折叠空白并忽略大小写。"""
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def _posted_course_codes(posted_to: str) -> set[str]:
    """提取 ``Posted to:`` 冒号前缀里的课程代码（兼容交叉列出的多个代码）。"""
    prefix = posted_to.split(":", 1)[0].upper()
    return {match.group(0) for match in _ANNOUNCEMENT_COURSE_CODE_RE.finditer(prefix)}


def group_announcement_entries(
    entries: list[dict[str, str]],
    courses: list[Course],
    *,
    ambiguous: dict[str, list[str]] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """把全局公告按 ``Posted to:`` 分发到课程，返回 ``{course.bb_id: entries}``。

    优先按规范化后的课程标题精确匹配；交叉列出课程在「我的课程」与公告页的标题
    不同（如只显示 MDS5122，而公告写 ``AIR5011/MDS5122:...``），再按 ``Posted to:``
    前缀里的课程代码兜底。只有唯一命中才分发。多门已选课同时命中时，按课程 ID
    将待核对的公告标题追加到 ``ambiguous``。机构公告和未选课程不影响扫描完整性。
    """
    groups: dict[str, list[dict[str, str]]] = {course.bb_id: [] for course in courses}
    by_title: dict[str, list[Course]] = {}
    for course in courses:
        key = _announcement_target_key(course.title)
        if key:
            by_title.setdefault(key, []).append(course)

    for entry in entries:
        posted_to = _posted_to(entry)
        if not posted_to:
            continue
        matches = by_title.get(_announcement_target_key(posted_to), [])
        if not matches:
            codes = _posted_course_codes(posted_to)
            matches = [course for course in courses if course.code and course.code.upper() in codes]
        if len(matches) == 1:
            groups[matches[0].bb_id].append(entry)
        elif matches and ambiguous is not None:
            # 诊断只保留单行标题，避免把临时链接、正文或发布人写入日志和 JSON。
            plain = plain_announcement_text(entry.get("title") or "")
            title = " ".join(re.sub(r"(?:\w*://|//|www\.)\S+", "", plain, flags=re.I).split())
            for course in matches:
                ambiguous.setdefault(course.bb_id, []).append(title[:120] or "(无标题)")
    return groups


def write_announcements(
    course: Course,
    course_dir: Path,
    entries: list[dict[str, str]],
    dry_run: bool,
    console: Console,
) -> int:
    """把已分发到该课程的公告写入 ``announcements.md``；返回条数（失败不阻塞主流程）。"""
    count = len(entries)
    if not count or dry_run:
        return count
    try:
        course_dir.mkdir(parents=True, exist_ok=True)
        path = course_dir / "announcements.md"
        text = build_announcements_markdown(course.title, entries)
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return count
        path.write_text(text, encoding="utf-8")
        console.log(f"    公告 x{count} → announcements.md")
    except Exception as exc:
        console.warn(f"公告写入失败（{course.code or course.title}）: {exc}")
        return 0
    return count
