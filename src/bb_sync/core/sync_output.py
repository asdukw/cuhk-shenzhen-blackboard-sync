"""同步计划、下载与待办结果的诊断输出。所有信息都经 Console 写入 stderr。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from bb_sync.blackboard.models import Course, DueFileStatus, DueItem, SavedFile, SyncStats
from bb_sync.core import due
from bb_sync.core.deadline_time import SOURCE_NAMES
from bb_sync.core.output import (
    STYLE_ACCENT,
    STYLE_BADGE,
    STYLE_ERROR,
    STYLE_HEADING,
    STYLE_MUTED,
    STYLE_SUCCESS,
    STYLE_TEXT,
    STYLE_WARN,
    Console,
)

if TYPE_CHECKING:
    from bb_sync.core.due_scan import DueScan


def print_plan(console: Console, courses: list[Course], root: Path, dry_run: bool) -> None:
    """开始下载前，先打印「将要写入哪些目录」的计划，方便确认落点。

    每个课程目录都显示为**绝对路径**——相对路径容易让人误判落盘位置。
    """
    console.rule("同步计划")
    console.line(("根目录: ", STYLE_MUTED), (str(root), STYLE_TEXT))
    console.log("课程目录:", level="muted")
    for course in courses:
        label = course.code or course.title
        console.line(
            ("  ", STYLE_TEXT),
            (f"{label:<10}", STYLE_ACCENT),
            (" → ", STYLE_MUTED),
            (str(root / course.slug), STYLE_MUTED),
        )
    console.line(
        ("合计 ", STYLE_MUTED),
        (str(len(courses)), STYLE_HEADING),
        (" 门课程", STYLE_MUTED),
        ("（dry-run，不会写入）" if dry_run else "", STYLE_WARN),
    )
    console.log("")


def print_course(console: Console, course: Course, course_dir: Path) -> None:
    console.line(
        ("=== ", STYLE_MUTED),
        (course.code or "?", f"{STYLE_ACCENT} {STYLE_HEADING}"),
        (" | ", STYLE_MUTED),
        (course.title, STYLE_HEADING),
        (" → ", STYLE_MUTED),
        (str(course_dir), STYLE_MUTED),
        (" ===", STYLE_MUTED),
    )


def print_summary(console: Console, stats: SyncStats, dry_run: bool) -> None:
    """汇总输出（stderr，人读）。"""
    console.rule("汇总")
    if dry_run:
        console.line(
            ("待下载: ", STYLE_TEXT),
            (str(stats.would_download), f"{STYLE_HEADING} {STYLE_WARN}"),
            (" 个文件（未实际下载）", STYLE_MUTED),
        )
    else:
        console.line(
            ("新下载 ", STYLE_TEXT),
            (str(stats.downloaded), f"{STYLE_HEADING} {STYLE_SUCCESS}"),
            (" 个，已存在跳过 ", STYLE_MUTED),
            (str(stats.exists), STYLE_HEADING),
            (" 个", STYLE_MUTED),
        )
    if stats.failed:
        console.line(
            ("! 失败 ", STYLE_WARN),
            (str(stats.failed), f"{STYLE_HEADING} {STYLE_WARN}"),
            (" 个", STYLE_WARN),
        )


def print_saved_files(console: Console, files: list[SavedFile]) -> None:
    """在 ``run`` 最后逐行列出本次新下载的文件（stderr）。

    行格式 ``[new] 课程 | 相对路径``——路径本身以类别目录开头（``lectures/``、
    ``assignments/hw2/``），不必再单独标一次类别。逐文件日志负责「跑的时候看进度」，
    这里负责「跑完了看这一轮到底多了什么」。没有新文件时不打印标题，避免空区块。
    """
    if not files:
        return
    console.rule("新下载明细")
    for saved in files:
        console.line(
            ("[new] ", STYLE_SUCCESS),
            (saved.course, STYLE_ACCENT),
            (" | ", STYLE_MUTED),
            (saved.name, STYLE_TEXT),
        )


def _incomplete_reasons(scan: DueScan, missing: set[str], status: DueFileStatus) -> list[str]:
    reasons = []
    if missing:
        reasons.append(f"未找到指定课程 {', '.join(sorted(missing))}")
    if scan.todo_failed:
        reasons.append(f"{scan.todo_failed} 门课 To Do 抓取失败")
    if scan.announcement_failed:
        reasons.append(f"{scan.announcement_failed} 门课公告抓取失败")
    if scan.content_failed:
        reasons.append(f"{scan.content_failed} 门课 Content 扫描不完整")
    if grades_failed := sum(bool(row.grades_error) for row in scan.coverage):
        reasons.append(f"{grades_failed} 门课 My Grades 读取失败")
    if detail_failed := sum(len(row.detail_errors) for row in scan.coverage):
        reasons.append(f"{detail_failed} 个作业详情未读全")
    if unmatched := sum(len(row.unmatched_columns) for row in scan.coverage):
        reasons.append(f"{unmatched} 个带截止日期的评分列未匹配原生入口，请核对")
    if status == DueFileStatus.SKIPPED_SCOPE:
        reasons.append("本次课程范围未覆盖原清单，请恢复完整范围或用 --root 指定新目录")
    if not reasons:
        reasons.append(
            "写入前发现旧清单中有未勾选的 To Do、公告、Content 任务或正文缺失，请重新核对"
        )
    return reasons


def report_due_status(
    console: Console, path: Path, scan: DueScan, missing: set[str], status: DueFileStatus
) -> None:
    """清单未更新时说明保护原因，预览与写入都保留日期和场次的核对提示。"""
    if not status.complete:
        reasons = _incomplete_reasons(scan, missing, status)
        console.warn(
            f"[due] 待办扫描不完整（{'，'.join(reasons)}），未写入 {path}。"
            f"本次仅供预览，共读到 {len(scan.items)} 项，请核对 Blackboard。"
        )
    elif status == DueFileStatus.DRY_RUN:
        console.log(f"[due] 待办 {len(scan.items)} 项（dry-run，未写入 due.md）")
    else:
        result = f"已写入 {path}" if status == DueFileStatus.WRITTEN else f"{path} 内容未变，未重写"
        console.line(
            ("[due] ", STYLE_ACCENT), (f"发现 {len(scan.items)} 项待办，{result}", STYLE_TEXT)
        )
        if note := due.conflict_note(scan.items):
            console.line(("[due] ", STYLE_ACCENT), (note, STYLE_WARN))
    for row in scan.coverage:
        for change in row.event_changes:
            old = str(change.old_date or "原日期未注明")
            new = "已取消" if change.cancelled else str(change.new_date or "新日期待确认")
            console.warn(f"[due] {row.course} · {change.title} · {old} → {new}，请核对公告")
    for item in scan.items:
        if item.date_conflict:
            console.warn(f"[due] {item.course_label} {item.title} · {item.review_reasons[0]}")
    review = sum(item.needs_review for item in scan.items)
    if review:
        console.warn(f"[due] {review} 项待办需要核对，请查看原文和交付要求。")


def _print_evidence(console: Console, item: DueItem) -> None:
    if item.content_due_text and item.content_due_text not in item.deliverables:
        console.log(f"      时间原文 · {item.content_due_text}")
    if item.needs_review:
        console.log(f"      待核对 · {'，'.join(item.review_reasons)}")
    for record in item.deadline_evidence:
        if (
            item.date_conflict
            or (record.source == "todo" and item.needs_review)
            or record.source
            in (
                "detail",
                "columns",
                "grades",
                "announcement",
            )
        ):
            console.log(f"      {SOURCE_NAMES[record.source]} · {record.display_text}")
    for requirement in (*item.deliverables, *item.requirements):
        console.log(f"      · {requirement}")
    if item.source_url:
        console.log(f"      来源 · {item.source_url}")


def print_due_item(console: Console, item: DueItem, day: date) -> None:
    due_date = due.display_date(item)
    if item.year_unverified:
        due_date += "（年份为推断）"
    if item.due_time:
        due_date += f" {item.due_time}"
    if item.date_conflict:
        due_date += "（时间冲突）"
    end = item.due_date or (item.due_window[1] if item.due_window else None)
    date_style = STYLE_TEXT if end else STYLE_MUTED
    if end is not None and end < day:
        due_date = f"{due_date}（{due.relative_due(item, day)}）"
        date_style = STYLE_ERROR  # 逾期 / 已考过：唯一需要马上去看的
    elif end == day:
        date_style = STYLE_WARN
    label = due.kind_label(item.kind)
    badge = f"【{label}】" if label else ""
    console.line(
        ("[due] ", STYLE_ACCENT),
        (due_date, date_style),
        (" | ", STYLE_MUTED),
        (item.course_label, STYLE_ACCENT),
        (" | ", STYLE_MUTED),
        (badge, STYLE_BADGE),
        (due.display_title(item), STYLE_TEXT),
        (" · VeriGuide" if item.provider == "veriguide" else "", STYLE_MUTED),
    )
    _print_evidence(console, item)


def print_due_details(
    console: Console, items: list[DueItem], failed: int = 0, *, today: date | None = None
) -> None:
    """在 ``run`` 最后逐行打印待办明细（stderr）。

    行格式 ``[due] 日期（状态）| 课程 | 标题``；只有**已经过去**的条目才带状态，
    否则整屏都是「还有 N 天」，反而看不出哪条已经过期。
    """
    if not items:
        if failed:
            console.log("[due] 没有可显示的待办明细（部分课程抓取失败）")
        else:
            console.log("[due] Congratulations! 没有待办。")
        return
    day = today or date.today()
    console.rule("待办明细")
    for item in items:
        print_due_item(console, item, day)
