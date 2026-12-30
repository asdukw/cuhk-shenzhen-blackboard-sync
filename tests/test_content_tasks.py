"""从课程正文、VeriGuide 和公告解析作业，核对交付要求、提交入口与任务身份。"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from bb_sync.blackboard import scraper
from bb_sync.blackboard.models import (
    BASE,
    ContentEntry,
    ContentScan,
    Course,
    DeadlineEvidence,
    DueItem,
)
from bb_sync.blackboard.scraper import (
    parse_announcement_due_items,
)
from bb_sync.core import due, scan_content, service
from bb_sync.core.content_tasks import (
    parse_content_tasks,
    saved_content_deadlines,
    saved_content_steps,
)
from bb_sync.core.deadline_time import resolve_deadline
from bb_sync.core.due import build_due_markdown, merge_due_items, write_due_markdown
from conftest import file_snapshot, paper_entry

# 正文要求与交付方式

_COURSE = Course("_11_1", "AAA1001")
_LIST = f"{BASE}/webapps/blackboard/content/listContent.jsp?course_id=_11_1&content_id=_22_1"
_WRAPPER = f"{BASE}/webapps/blackboard/content/contentWrapper.jsp"
_NATIVE = f"{BASE}/webapps/assignment/uploadAssignment"
_TODAY = date(2026, 12, 25)


def test_content_tasks_import_without_browser() -> None:
    """全新进程中导入正文解析器，避免已加载的抓取器干扰判断。"""
    src = Path(__file__).resolve().parents[1] / "src"
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from bb_sync.core import content_tasks, deadline_text
assert 'bb_sync.core.due' not in sys.modules
assert 'bb_sync.blackboard.scraper' not in sys.modules
assert not any(name == 'playwright' or name.startswith('playwright.') for name in sys.modules)
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", code, str(src)], check=True, timeout=30)


def _entry(title: str, text: str, href: str = "") -> ContentEntry:
    return ContentEntry(_COURSE.bb_id, "_33_1", title, text, _LIST, href)


def test_two_courses_with_shared_instructions_and_distinct_portals():
    """两门课各一篇，选题与多个交付步骤不应拆成额外作业。"""
    body = (
        "1、AAA1001和BBB1002两门课程需分别提交1篇中文论文，分开提交。分数登录以纸质版为依据。"
        "2、纸质版提交时间是第13周课堂上（即2026年12月10-11日课堂上）。"
        "请在提交纸质版前在BB提交电子版。\n"
        "3、字数不低于2000字，格式为WORD文档，首页应列明姓名和学号。"
        "4、文字复制比不能超过20%，利用人工智能（AI）工具进行创作属违规行为。\n"
        "附录（1）选题\n主题一：参考2026年11月1日提交的学术论文。\n"
        "主题二：自拟论文题目。\n主题三：请提交一份阅读笔记。"
    )
    entry = replace(
        _entry("AAA1001期末论文提交入口", body, _WRAPPER), icon_alt="Veriguide Assignment"
    )
    second = Course("_44_1", "BBB1002")
    other = replace(
        entry,
        course_id=second.bb_id,
        content_id="_55_1",
        title="BBB1002期末论文提交入口",
        source_url=_LIST.replace("_11_1", "_44_1"),
    )
    for course, source in [(_COURSE, entry), (second, other)]:
        [task] = parse_content_tasks([entry, other, entry], course, today=_TODAY)
        assert task.title == "期末论文" and task.kind == "assignment"
        assert task.content_id == source.content_id and task.course_id == course.bb_id
        assert task.provider == "veriguide" and task.source_url == source.source_url
        assert task.sources == ("content",)
        assert task.due_date is None and task.needs_review
        assert task.due_window == (date(2026, 12, 10), date(2026, 12, 11))
        assert len(task.deliverables) == 2
        assert "电子版" in task.deliverables[0] and "第13周" in task.deliverables[1]
        for keyword in ("2000字", "WORD", "20%", "违规", "纸质版为依据"):
            assert any(keyword in rule for rule in task.requirements)
        assert "选题" not in str(task.as_dict())
        assert any("12月10-11日" in line for line in task.evidence)


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Assignment 2", "Submit the PDF by December 10, 2026."),
        ("Project", "Deadline:\n10 December 2026"),
        ("Final paper", "Due 12/10/26"),
        ("报告", "请于2026年12月10日提交。"),
        ("作业2", "截止时间：2026-12-10 23:59。"),
        ("课程要求", "请在2026年12月10日前提交课程报告。"),
        ("HW 3", "Submit your answers by December 10, 2026."),
    ],
)
def test_exact_dates_include_old_assignments(title, body):
    [task] = parse_content_tasks([_entry(title, body)], _COURSE, today=_TODAY)
    assert task.due_date == date(2026, 12, 10)
    assert not task.needs_review
    assert task.due_window is None
    [record] = task.deadline_evidence
    assert not record.year_inferred


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("课程介绍", "本学期有两篇论文。"),
        ("打开课程网站", ""),
        ("Lecture notes", "How to submit your assignment by December 1."),
        ("Assignment 2 solutions", "Deadline: December 1"),
        ("Sample essay", "Please submit your essay by November 10."),
        ("作业参考答案", "提交截止时间是2026年12月1日。"),
        ("练习", "无需提交。"),
        ("Project", "Due to network issues, the schedule has changed."),
        ("参考材料", "示例：请在12月1日前提交作业。"),
    ],
)
def test_wrapper_or_incidental_mention_is_not_an_assignment(title, body):
    assert parse_content_tasks([_entry(title, body, _WRAPPER)], _COURSE) == []


def test_same_title_different_ids_are_not_duplicates():
    a = _entry("Final report", "", _NATIVE)
    b = replace(a, content_id="_34_1", icon_alt="VeriGuide Assignment", href=_WRAPPER)
    tasks = parse_content_tasks([a, b], _COURSE)
    assert [t.provider for t in tasks] == ["blackboard", "veriguide"]
    assert all(t.needs_review and t.due_date is None for t in tasks)


@pytest.mark.parametrize(
    "body",
    [
        "纸质版在第13周课堂提交。",
        "提交时间另行通知。",
        "请于2026年2月30日提交。",
        "作业截止日期为2026年11月1日。报告截止日期为2026年11月5日。",
    ],
)
def test_missing_invalid_or_conflicting_date_stays_visible(body):
    [task] = parse_content_tasks([_entry("作业", body)], _COURSE, today=_TODAY)
    assert task.needs_review and task.due_date is None
    assert any(body.split("。")[0] in line for line in task.evidence)


def test_weak_evidence_requires_review():
    [task] = parse_content_tasks(
        [_entry("Week 4", "Please upload a PDF by December 10, 2026.")], _COURSE
    )
    assert task.needs_review
    assert task.due_date == date(2026, 12, 10)


@pytest.mark.parametrize(
    "text",
    [
        "截止日期：12月10日至12月11日",
        "Please submit on Dec. 10–11, 2026.",
        "Deadline: December 10 to 11",
    ],
)
def test_shortened_date_windows(text):
    [task] = parse_content_tasks([_entry("Assignment 1", text)], _COURSE, today=_TODAY)
    assert task.due_date is None and task.needs_review
    assert task.due_window == (date(2026, 12, 10), date(2026, 12, 11))


def test_attachment_metadata_does_not_imply_file_format():
    body = (
        "HW_1.pdf (230.42 KB)\nProject Handbook.docx (2 MB)\n"
        "The submission deadline is December 26, 2026, at 11:59:59 PM (Shanghai time, UTC+8).\n"
        "Please submit a single PDF named answers.pdf"
    )
    [item] = parse_content_tasks([_entry("Assignment 1", body, _NATIVE)], _COURSE, today=_TODAY)
    assert item.requirements == ("Please submit a single PDF named answers.pdf",)
    assert item.due_date == date(2026, 12, 26)
    assert "11:59:59 PM (Shanghai time, UTC+8)" in item.content_due_text
    assert item.as_dict()["content_due_text"] == item.content_due_text


def test_requirements_keep_enumeration_and_example_in_context():
    listing = "Before submitting, check that your source ZIP, report and videos open correctly."
    naming = "Name your ZIP file by group (e.g. Team01.zip)."
    body = f"You can download Templates.zip from the course page.\n{listing}\n{naming}"
    [item] = parse_content_tasks([_entry("Project", body, _NATIVE)], _COURSE, today=_TODAY)
    assert item.requirements == (listing, naming)


@pytest.mark.parametrize("provider", ["content", "veriguide", "blackboard"])
@pytest.mark.parametrize(
    ("body", "step", "clock"),
    [
        ("无需提交纸质版，请在2026年12月27日前上传电子版。", "电子版", ""),
        ("请于2026年12月27日18:00前上传电子版，不必提交纸质版。", "电子版", "18:00"),
        ("无需在12月26日12:00前提交纸质版，但仍须在12月27日前上传电子版。", "电子版", ""),
        ("电子版不用提交，但纸质版请于2026年12月27日18:00前上交。", "纸质版", "18:00"),
        ("无需提交纸质版但须在2026年12月27日前上传电子版。", "电子版", ""),
        (
            "Do not submit a hard copy, but please upload a soft copy by December 27, 2026, at 18:00.",
            "soft copy",
            "18:00",
        ),
        (
            "No hard copy submission is required. Please upload your soft copy by December 27, 2026.",
            "soft copy",
            "",
        ),
    ],
)
def test_only_required_delivery_has_a_checkbox_and_time(provider, body, step, clock):
    entry = _entry("期末论文", body, _NATIVE if provider == "blackboard" else "")
    if provider == "veriguide":
        entry = replace(entry, icon_alt="VeriGuide Assignment", href=_WRAPPER)
    [raw] = parse_content_tasks([entry], _COURSE, today=_TODAY)
    task = resolve_deadline(raw)
    assert task.provider == provider
    assert task.due_date == date(2026, 12, 27) and task.due_time == clock
    assert not task.needs_review
    [delivery] = task.deliverables
    assert step in delivery and "12:00" not in task.content_due_text
    assert not any(s in delivery.lower() for s in ("无需", "不必", "不用", "do not", "no hard"))


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("期末论文（无需提交纸质版）", "请在12月27日前提交电子版。"),
        ("Final Paper due December 27, 2026", "Do not submit a hard copy."),
        ("期末论文", "参考文献须按标准格式标注。请于 2026年12月27日 18:00 前提交。"),
        ("Final Paper", "References must follow APA style. Please submit by December 27, 2026."),
        ("Final Project Slides", "Please submit your slides by December 27, 2026 at 18:00."),
        ("Final Project Slides", "Upload your slides by December 27, 2026."),
        ("Final Project Slides", "Your presentation slides must be submitted by December 27."),
    ],
)
def test_material_keywords_do_not_hide_required_work(title, body):
    [item] = parse_content_tasks([_entry(title, body)], _COURSE, today=_TODAY)
    assert item.due_date == date(2026, 12, 27) and not item.needs_review


def test_reference_instructions_kept_and_bibliography_dates_ignored():
    text = (
        "参考文献应按规定标注，全文 2000 字。请在2026年12月27日前上传电子版。\n"
        "参考文献：\n[1] 参考2026年11月3日提交的论文。"
    )
    [task] = parse_content_tasks([_entry("期末论文", text)], _COURSE, today=_TODAY)
    assert task.due_date == date(2026, 12, 27)
    assert "2000 字" in task.requirements[0] and "11月3日" not in str(task.as_dict())


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("期末论文", "请勿提交电子版。"),
        ("期末论文", "无需提交纸质版和电子版。"),
        ("期末论文", "无需提交纸质版，也不用提交电子版。"),
        ("期末论文", "示例：无需提交纸质版，请于12月27日前上传电子版。"),
        ("Final Paper", "Do not submit a hard copy or upload a soft copy."),
        ("Final Paper", "No hard copy submission is required."),
        ("Final Paper", "You are not required to upload your paper by December 27."),
        ("Final Paper", "References:\n[1] Submission deadline: December 27, 2026."),
        ("Final Project Slides Template", "Please submit your slides by December 27, 2026."),
        ("Lecture Slides", "The project deadline is December 27, 2026."),
        ("Final Project Slides", "How to submit slides by December 27, 2026."),
        ("Final Project Slides", "Do not upload your slides by December 27, 2026."),
        ("作业（无需提交）", "截止时间：12月27日。"),
        ("期末论文提交要求", "无需提交纸质版或电子版。"),
        ("Assignment 2 submission", "No submission is required."),
    ],
)
def test_exemptions_examples_and_reference_materials_do_not_create_tasks(title, body):
    assert parse_content_tasks([_entry(title, body)], _COURSE, today=_TODAY) == []


@pytest.mark.parametrize(
    "body",
    [
        "请于12月27日，在BB上传电子版，无需提交纸质版。",
        "无需纸质版，仅需提交电子版，截止日期为12月27日。",
        "参考文献\n[1] 参考2026年11月1日提交的文章。\n提交要求\n请于12月27日前提交电子版。",
        "附录（1）选题\n主题一：请于11月1日提交读书报告。\n提交安排：请于12月27日前提交电子版。",
        "References:\n[1] Submission Deadline, December 9, 2026.\nSubmission instructions:\nPlease submit a soft copy by December 27.",
    ],
)
def test_submission_section_and_context_before_action_survive(body):
    [task] = parse_content_tasks([_entry("期末论文", body)], _COURSE, today=_TODAY)
    assert task.due_date == date(2026, 12, 27) and not task.needs_review
    [step] = task.deliverables
    assert "无需" not in step


@pytest.mark.parametrize(
    "body",
    [
        "无需提交纸质版，原截止日期为12月27日。",
        "Do not upload your soft copy, or submit a hard copy by December 27.",
        "无需上传电子版，或者提交纸质版。",
    ],
)
def test_negated_list_does_not_resurrect_a_submission(body):
    assert parse_content_tasks([_entry("期末论文", body)], _COURSE, today=_TODAY) == []


@pytest.mark.parametrize(
    ("title", "body"),
    [
        (
            "Project",
            "Submit the report by December 27 at 12:00. Submit slides by December 27 at 17:00.",
        ),
        (
            "Project",
            "Submit the report by December 27 at 12:00 and submit slides by December 27 at 17:00.",
        ),
        ("Project", "Submit the report by December 27 at 12:00 and slides at 17:00."),
        ("Project report due December 27 at 12:00", "Submit slides by December 27 at 17:00."),
    ],
)
def test_same_day_deliveries_keep_both_clocks_and_sentences(title, body, tmp_path):
    [task] = parse_content_tasks([_entry(title, body, _NATIVE)], _COURSE, today=_TODAY)
    day = date(2026, 12, 27)
    assert task.date_conflict and task.needs_review and not task.due_time
    report, slides = task.deadline_evidence
    assert report.day == slides.day == task.due_date == day
    assert report.url == slides.url == _LIST
    assert report.time == "12:00" and "report" in report.text
    assert slides.time == "17:00" and "slides" in slides.text
    # 系统给出的其中一个时刻不能让另一条正文消失。
    merged = resolve_deadline(task, DeadlineEvidence("detail", day, "17:00", "17:00"))
    assert merged.needs_review and not merged.due_time
    assert merged.as_dict()["deadline_evidence"] == [e.as_dict() for e in merged.deadline_evidence]
    path = tmp_path / "due.md"
    write_due_markdown(path, [_COURSE], [merged], today=_TODAY)
    text = path.read_text(encoding="utf-8")
    assert "待核对" in text and "12:00" in text and "17:00" in text
    assert text.count("<!-- bb-sync:item") == 1


@pytest.mark.parametrize("today", [_TODAY, date(2027, 5, 1)])
def test_repeated_clock_prefers_explicit_year_without_creating_conflict(today):
    body = "请于2026年12月27日下午5:00前提交报告。截止时间为12月27日17:00。"
    [task] = parse_content_tasks(
        [_entry("报告截止时间为12月27日17:00", body)], _COURSE, today=today
    )
    [stamp] = task.deadline_evidence
    assert not stamp.year_inferred and "2026年" in stamp.text
    assert task.due_date == date(2026, 12, 27)
    assert not task.needs_review and task.due_time == "17:00"


@pytest.mark.parametrize(
    ("title", "text", "expected"),
    [
        ("AAA1001", "October 23rd", date(2026, 10, 23)),
        ("AAA1001: Demo_2026", "October 23rd", date(2026, 10, 23)),
        ("AAA1001: Demo 2025-26 Term 1", "October 23rd", date(2025, 10, 23)),
        ("AAA1001: Demo 2026/2027 Term 2", "March 1", date(2027, 3, 1)),
    ],
)
def test_yearless_deadline_uses_course_term_when_available(title, text, expected):
    course = replace(_COURSE, title=title)
    entry = _entry("Assignment 1", f"The due date is {text}, at 11:59:59 PM.")
    [task] = parse_content_tasks([entry], course, today=date(2027, 1, 1))
    [record] = task.deadline_evidence
    assert task.due_date == expected and task.due_time == "23:59:59"
    assert record.year_inferred and record.as_dict()["year_inferred"] is True


def test_weekday_between_month_day_and_year_never_hides_explicit_year():
    entry = _entry("Project", "Due by: 23:59, December 18 (Friday), 2026.")
    for today in (_TODAY, date(2027, 1, 1)):
        [task] = parse_content_tasks([entry], _COURSE, today=today)
        [record] = task.deadline_evidence
        assert not record.year_inferred
        assert task.due_date == date(2026, 12, 18) and task.due_time == "23:59"


@pytest.mark.parametrize(
    "body",
    [
        "报告截止时间为2026年12月27日。幻灯片截止时间为2026年12月28日。",
        "The deadline for the report is December 27, 2026. The deadline for the slides is December 28, 2026.",
    ],
)
def test_different_content_dates_keep_each_delivery_without_a_single_deadline(body):
    [task] = parse_content_tasks([_entry("Assignment 1", body)], _COURSE, today=_TODAY)
    assert task.due_date is None and task.date_conflict and task.needs_review
    assert [e.day for e in task.deadline_evidence] == [date(2026, 12, 27), date(2026, 12, 28)]
    assert all(e.url == _LIST and e.source == "content" for e in task.deadline_evidence)
    assert resolve_deadline(task) == task


@pytest.mark.parametrize(
    "title", ["Project C-", "Project C_", "Project C++", "Project α", "Lab 1-2"]
)
def test_content_title_preserves_distinct_symbols(title):
    [task] = parse_content_tasks([_entry(title, "", _NATIVE)], _COURSE, today=_TODAY)
    assert task.title == title


@pytest.mark.parametrize(
    "body",
    [
        "The deadline has moved from December 26, 2026 at 12:00 to December 27, 2026 at 20:00.",
        "The deadline has been extended from December 26 to December 27, 2026 at 20:00.",
        "提交时间由2026年12月26日12:00改至2026年12月27日20:00。",
    ],
)
def test_change_is_not_a_submission_window(body):
    [task] = parse_content_tasks([_entry("Assignment 1", body)], _COURSE, today=_TODAY)
    assert task.due_date == date(2026, 12, 27) and task.due_time == "20:00"
    assert not task.due_window and not task.needs_review
    assert len(task.deadline_evidence) == 1


@pytest.mark.parametrize("prefix", ["Do not submit by", "Example: submit by"])
def test_excluded_sentences_break_the_reschedule_chain(prefix):
    text = f"Submit the report by December 27, 2026 at 20:00.\n{prefix} December 28, 2026.\nExtended to December 30, 2026."
    [item] = parse_content_tasks([_entry("Report", text)], _COURSE, today=_TODAY)
    assert item.due_date == date(2026, 12, 27)
    assert item.due_time == "20:00"


# 论文小节、参考文献与示例

_SECTION_COURSE = Course("_11_1", "TST1001")


@pytest.fixture(params=["content", "blackboard", "veriguide"])
def provider(request):
    return request.param


def _read_section(provider, title, text):
    href = f"{BASE}/webapps/assignment/uploadAssignment" if provider == "blackboard" else ""
    icon = "VeriGuide Assignment" if provider == "veriguide" else ""
    entry = ContentEntry(_SECTION_COURSE.bb_id, "_2_1", title, text, "", href, icon_alt=icon)
    return parse_content_tasks([entry], _SECTION_COURSE, today=_TODAY)


@pytest.mark.parametrize(
    ("section", "clock"),
    [
        ("截止日期：2026年12月27日 17:00，须在 VeriGuide 提交期末论文。", "17:00"),
        ("三、提交要求\n请于2026年12月27日前提交电子版。", ""),
        ("五、提交方式：请于2026年12月27日前在VeriGuide提交电子版。", ""),
        ("（四）提交时间：请于2026年12月27日 17:00 前交电子版。", "17:00"),
        (
            "Submission Deadline: December 27, 2026, 5:00 PM. Submit the final paper via VeriGuide.",
            "17:00",
        ),
    ],
)
@pytest.mark.parametrize(
    "references",
    [
        "参考文献\n[1] 参考11月1日提交的学术论文。",
        "附录（1）选题\n主题一：请于11月1日前提交读书报告。",
        "References\n[1] Submission Deadline: November 1, 2026.",
    ],
)
def test_submission_heading_ends_references(provider, references, section, clock):
    [item] = _read_section(provider, "期末论文", f"{references}\n{section}")
    assert item.provider == provider
    assert (item.due_date, item.due_time) == (date(2026, 12, 27), clock)
    assert not item.needs_review
    [stamp] = item.deadline_evidence
    assert "27" in stamp.text and "11月1日" not in str(item.as_dict())
    assert "November 1" not in str(item.as_dict())


@pytest.mark.parametrize(
    ("title", "text", "day", "clock"),
    [
        ("论文模板与提交要求", "请于2026年12月27日前上传期末论文电子版至 VeriGuide。", 27, ""),
        (
            "Assignment 2: Submission Template",
            "Assignment 2 is due December 28, 2026 at 17:00.",
            28,
            "17:00",
        ),
        (
            "Assignment 1 Solutions and Assignment 2 Released",
            "Assignment 1 solutions are attached. Assignment 2 is due December 28, 2026 at 17:00.",
            28,
            "17:00",
        ),
        (
            "Assignment 1",
            "Please submit your solutions to Assignment 1 by December 29, 2026 at 17:00.",
            29,
            "17:00",
        ),
        (
            "Assignment 1",
            "Assignment 1 is not due on December 26, 2026 but is due on December 29, 2026 at 17:00.",
            29,
            "17:00",
        ),
        (
            "Assignment 1",
            "No deadline extensions will be granted for Assignment 1 due December 29, 2026 at 17:00.",
            29,
            "17:00",
        ),
        ("Assignment 1", "Assignment 1 is not due until December 29, 2026 at 17:00.", 29, "17:00"),
        (
            "Assignment 1",
            "Upload the PDF to Blackboard. No need to submit a hard copy. Deadline: December 27, 2026 at 16:00.",
            27,
            "16:00",
        ),
        (
            "Assignment 1",
            "You do not need to submit a hard copy and should upload the PDF by December 27, 2026.",
            27,
            "",
        ),
        (
            "期末论文",
            "无需在2026年12月26日23:59前交论文，请在2026年12月29日17:00前提交电子版。",
            29,
            "17:00",
        ),
        ("期末论文", "无需提交纸质版，期末论文截止日期为12月29日17:00。", 29, "17:00"),
        ("期末论文", "请提交电子版，无需交纸质版，截止日期为12月29日17:00。", 29, "17:00"),
    ],
)
def test_explicit_work_survives_mixed_materials_and_exemptions(provider, title, text, day, clock):
    [item] = _read_section(provider, title, text)
    assert item.provider == provider
    assert (item.due_date, item.due_time) == (date(2026, 12, day), clock)
    assert not item.needs_review and not item.date_conflict
    [stamp] = item.deadline_evidence
    assert "12月26日" not in stamp.text and "December 26" not in stamp.text
    assert not any("无需" in s or "hard copy" in s for s in item.deliverables)


@pytest.mark.parametrize(
    ("title", "text"),
    [
        ("Assignment 1", "I will post the upload link on December 27, 2026."),
        ("Assignment 1", "Submission template available on December 27, 2026."),
        (
            "Assignment 1",
            "Submit a hard copy. No need to submit a hard copy. Deadline: December 27, 2026.",
        ),
        ("期末论文", "请提交纸质版。无需提交纸质版。截止日期：12月27日。"),
        ("Assignment 1", "For example, you can submit a ZIP file. Deadline: December 27, 2026."),
        ("Assignment 1", "No need to submit a hard copy. Deadline: December 27, 2026."),
        ("期末论文", "请勿在2026年12月27日前交报告。"),
        ("期末论文", "参考文献\n[1] 截止日期：2026年12月27日，须提交论文。"),
        ("期末论文", "附录（1）选题\n主题一：请于12月27日提交读书报告。"),
        ("Final Paper", "References:\n[1] Smith. Submission Deadline: December 27, 2026."),
    ],
)
def test_incidental_dates_never_supply_a_deadline(provider, title, text):
    items = _read_section(provider, title, text)
    if provider == "content":
        assert not items
    else:
        [item] = items
        assert item.needs_review and not item.due_date and not item.deadline_evidence


@pytest.mark.parametrize(
    ("title", "text"),
    [
        ("Assignment 2 solutions", "Deadline: December 27, 2026."),
        ("Assignment 2: Submission Template", "A template is attached."),
        ("论文模板与提交要求", "无需提交论文。"),
        ("作业提交教程", "请于12月27日前上传作业。"),
        ("How to upload an assignment", "Please upload a PDF by December 27."),
    ],
)
def test_teaching_materials_alone_are_not_tasks(title, text):
    assert not _read_section("content", title, text)


def test_unreadable_clock_survives_a_date_only_record_and_a_valid_clock(provider):
    [item] = _read_section(
        provider,
        "期末论文",
        "截止日期为2026年12月27日。请于12月27日25:00前交论文。电子版截止日期为12月27日17:00。",
    )
    assert item.due_date == date(2026, 12, 27)
    assert item.needs_review and not item.due_time
    assert any(e.clock_unparsed and "25:00" in e.text for e in item.deadline_evidence)
    assert any(e.time == "17:00" for e in item.deadline_evidence)


# 部分免交、入口发布与独立截止时间


@pytest.mark.parametrize(
    ("title", "text", "clock"),
    [
        (
            "Assignment 1",
            "Please submit Assignment 1 via the submission link posted on Blackboard by December 27 at 20:00.",
            "20:00",
        ),
        ("Assignment 1", "Deadline extension: December 27, 2026 at 20:00.", "20:00"),
        (
            "Assignment 1",
            "References\n[1] Due November 10.\nDeadline extension:\nDecember 27, 2026 at 20:00.",
            "20:00",
        ),
        (
            "Assignment 1",
            "Due December 25 at 10:00. Submission deadline extension: December 27, 2026 at 20:00.",
            "20:00",
        ),
        ("Assignment 1", "Assignment 1 is due December 27\nat 20:00.", "20:00"),
        ("Assignment 1", "Deadline: December 27 at noon.", "12:00"),
        ("Assignment 1", "Deadline: December 27;\nat 20:00.", ""),
        ("期末论文", "截止日期为12月27日。\n晚上8点。", ""),
        ("Assignment 1", "Assignment 1 is due December 27, and results will be posted at 8PM.", ""),
        ("Assignment 1", "Assignment 1 is due December 27\nGrades will be posted at 8PM.", ""),
    ],
)
def test_content_deadline_and_saved_excerpt_agree(provider, title, text, clock):
    [item] = _read_section(provider, title, text)
    assert not item.needs_review
    assert (item.due_date, item.due_time) == (date(2026, 12, 27), clock)
    [stamp] = item.deadline_evidence
    assert stamp.source == "content" and "27" in stamp.text
    [saved] = saved_content_deadlines(item.content_due_text, date(2026, 12, 27))
    assert (saved.day, saved.time) == (item.due_date, item.due_time)


@pytest.mark.parametrize(
    ("title", "text"),
    [
        ("期末论文", "无需提交纸质版，但论文截止日期为12月27日。"),
        ("Final Paper", "No need to submit a video, but the report is due on December 27."),
        ("Assignment 1", "No need to submit a hard copy. PDF due December 27."),
        (
            "Assignment 1",
            "Please upload the PDF. No need to submit a hard copy. Deadline for the hard copy: December 25. PDF due December 27.",
        ),
        ("Assignment 2", "Do not submit Assignment 1. Assignment 2 is due December 27."),
        ("Assignment 1", "No need to submit a hard copy. Assignment 1 is due December 27."),
        (
            "期末论文",
            "无需提交纸质版。纸质版截止日期为12月25日。请于12月27日前上传电子版。",
        ),
        (
            "Assignment 1",
            "No need to submit a video. Video due December 25. Please submit the report by December 27.",
        ),
    ],
)
def test_waived_object_does_not_cancel_another_or_supply_its_deadline(provider, title, text):
    [item] = _read_section(provider, title, text)
    assert item.due_date == date(2026, 12, 27) and not item.needs_review
    [stamp] = item.deadline_evidence
    assert "27" in stamp.text and "25" not in stamp.text
    assert not any("纸质版" in step or "video" in step.lower() for step in item.deliverables)


@pytest.mark.parametrize(
    "text",
    [
        "No need to submit a hard copy. Hard copy deadline: December 27.",
        "无需提交纸质版，纸质版截止日期为12月27日。",
        "无需提交论文，但论文截止日期为12月27日。",
        "No need to submit a report. Report due December 27.",
        "No need to submit a hard copy or a video. A video is due December 27.",
        "No need to submit Assignment 1. Assignment 1 is due December 27.",
        "The submission link was posted on December 27.",
        "Request for deadline extension: December 27.",
        "Registration deadline extension: December 27.",
        "Submission deadline extension request by December 27.",
        "No deadline extensions after December 27.",
        "The submission link will be posted on December 27.",
        "References\n[1] No deadline extensions after December 27.\nPlease submit by December 28.",
    ],
)
def test_waived_deadline_or_publication_is_not_an_active_delivery(provider, text):
    items = _read_section(provider, "Assignment 1", text)
    if provider == "content":
        assert not items
    else:
        [item] = items
        assert item.needs_review and not item.due_date and not item.deadline_evidence
        assert not item.deliverables


# 内容来源合并与清单勾选

_PAPER_COURSE = Course("_1_1", "CEC5000")
START = date(2026, 12, 10)
END = date(2026, 12, 11)
PAPER = DueItem(
    _PAPER_COURSE.bb_id,
    _PAPER_COURSE.code,
    _PAPER_COURSE.title,
    "期末论文",
    None,
    kind="assignment",
    content_id="_2_1",
    provider="veriguide",
    source_url=f"{BASE}/webapps/blackboard/content/listContent.jsp?course_id=_1_1&content_id=_9_1",
    sources=("content",),
    due_window=(START, END),
    deliverables=("先交电子版", "课堂交纸质版"),
    requirements=("至少 2000 字", "使用 Word"),
    review_reasons=("请核对所在班级的上课日期",),
)


def test_content_merge_preserves_distinct_items_across_courses_and_sections():
    """两门课的正文完全一样，同名的两个独立入口也不能少。"""
    parallel = replace(PAPER, course_id="_4_1")
    other = replace(PAPER, content_id="_3_1")
    assert due.merge_due_items([], [], [PAPER, PAPER, parallel, other]) == [PAPER, parallel, other]


def test_content_merge_keeps_three_sources_and_flags_conflicting_deadlines():
    todo = DueItem("_1_1", "CEC5000", "CEC5000", "HW2", START, sources=("todo",))
    notice = replace(todo, kind="assignment", title="Homework 2", sources=("announcement",))
    entry = replace(PAPER, title="Assignment 2", due_date=END, due_window=None, review_reasons=())
    (merged,) = due.merge_due_items([todo], [notice], [entry])
    assert merged.title == todo.title and merged.due_date == START
    assert merged.sources == ("todo", "announcement", "content")
    assert merged.deliverables == PAPER.deliverables
    assert merged.needs_review
    assert "2026-12-10" in merged.review_reasons[0] and "2026-12-11" in merged.review_reasons[0]


def test_content_merge_is_conservative_about_titles():
    todo = DueItem("_1_1", "CEC5000", "CEC5000", "Project 1", START, sources=("todo",))
    entry = replace(PAPER, title="Project 2", due_date=START, due_window=None)
    assert due.merge_due_items([todo], [], [entry]) == [todo, entry]
    # 相同日期与相同标题仍不足以从两个不同的入口里选择一个。
    a = replace(entry, title=todo.title)
    b = replace(a, content_id="_6_1")
    assert len(due.merge_due_items([todo], [], [a, b])) == 3
    identified = replace(todo, content_id=b.content_id)
    merged = due.merge_due_items([identified], [], [a, b])
    assert len(merged) == 2 and merged[0].content_id == b.content_id
    assert merged[0].sources == ("todo", "content")


def test_content_window_sort_and_status():
    other = replace(PAPER, due_date=END, due_window=None)
    assert due.sort_due_items([other, PAPER]) == [PAPER, other]
    before = due.build_due_markdown([_PAPER_COURSE], [PAPER], today=date(2026, 12, 9))
    assert "距最早交付日还有 1 天" in before
    assert "2026-12-10 至 2026-12-11" in before and "日期未知" not in before
    assert "[Content](" + PAPER.source_url + ")" in before and "VeriGuide" in before
    assert "其中公告里的" not in before and PAPER.review_reasons[0] in before
    assert "至少 2000 字" in before
    assert "交付区间内" in due.build_due_markdown([_PAPER_COURSE], [PAPER], today=END)
    after = due.build_due_markdown([_PAPER_COURSE], [PAPER, other], today=date(2026, 12, 25))
    assert "提交状态未核实" in after and "已逾期" not in after


def test_content_checked_by_identity_and_step(tmp_path: Path):
    path = tmp_path / "due.md"
    other = replace(PAPER, content_id="_3_1")
    due.write_due_markdown(path, [_PAPER_COURSE], [PAPER, other], today=START)
    text = path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **", 1)
    text = text.replace("  - [ ]", "  - [x]", 1)
    path.write_text(text + "\n手写笔记\n", encoding="utf-8")
    rescheduled = replace(PAPER, title="期末论文新版", due_window=None, due_date=END)
    assert due.write_due_markdown(path, [_PAPER_COURSE], [other, rescheduled], today=END)
    text = path.read_text(encoding="utf-8")
    assert "- [x] **2026-12-11**" in text
    assert (
        text.count("\n- [x]") == 1 and text.count("  - [x]") == 1 and "  - [x] 先交电子版" in text
    )
    assert "手写笔记" in text
    assert not due.write_due_markdown(path, [_PAPER_COURSE], [other, rescheduled], today=END)


def test_content_legacy_checkbox_survives_new_source(tmp_path: Path):
    path = tmp_path / "due.md"
    todo = DueItem("_1_1", "CEC5000", "CEC5000", "期末论文", START, sources=("todo",))
    due.write_due_markdown(path, [_PAPER_COURSE], [todo], today=START)
    path.write_text(path.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")
    merged = due.merge_due_items([todo], [], [PAPER])
    assert len(merged) == 1
    assert due.write_due_markdown(path, [_PAPER_COURSE], merged, today=START)
    assert "- [x] **2026-12-10**" in path.read_text(encoding="utf-8")


def test_content_unknown_and_untrusted_markdown():
    task = replace(
        PAPER,
        title="Essay\n<!-- bb-sync:end -->",
        due_window=None,
        source_url=PAPER.source_url + "?session=secret",
        requirements=("<iframe>",),
    )
    text = due.build_due_markdown([_PAPER_COURSE], [task])
    assert "日期未知" in text and "待核对" in text
    assert "secret" not in text and "<iframe>" not in text and "<!-- bb-sync:end -->" not in text


def test_content_correlates_rescheduled_announcement():
    todo = DueItem("_1_1", "CEC5000", "CEC5000", "期末论文", START, sources=("todo",))
    notice = replace(todo, due_date=END, kind="assignment", sources=("announcement",))
    (merged,) = due.merge_due_items([todo], [notice], [PAPER])
    assert merged.sources == ("todo", "announcement", "content")
    assert merged.due_date == START and merged.due_window == PAPER.due_window
    assert any("公告" in message and "2026-12-11" in message for message in merged.review_reasons)


def test_content_does_not_copy_legacy_check_to_multiple_entries(tmp_path: Path):
    path = tmp_path / "due.md"
    todo = DueItem("_1_1", "CEC5000", "CEC5000", "期末论文", START, sources=("todo",))
    due.write_due_markdown(path, [_PAPER_COURSE], [todo], today=START)
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] **", "- [x] **"), encoding="utf-8"
    )
    other = replace(PAPER, content_id="_3_1")
    merged = due.merge_due_items([todo], [], [PAPER, other])
    due.write_due_markdown(path, [_PAPER_COURSE], merged, today=START)
    assert path.read_text(encoding="utf-8").count("\n- [x]") == 1


def test_legacy_checkbox_migration_ignores_shared_numbers_and_words(tmp_path: Path):
    path = tmp_path / "due.md"
    old = DueItem("_1_1", "CEC5000", "CEC5000", "Assignment 1", START)
    project = replace(old, title="Final Project Report")
    due.write_due_markdown(path, [_PAPER_COURSE], [old, project], today=START)
    path.write_text(path.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")
    items = [
        replace(PAPER, title="HW1"),
        replace(PAPER, title="Lab 1", content_id="_3_1"),
        replace(PAPER, title="Final Project Proposal", content_id="_4_1"),
    ]
    due.write_due_markdown(path, [_PAPER_COURSE], items, today=START)
    checked = [s for s in path.read_text(encoding="utf-8").splitlines() if s.startswith("- [x]")]
    assert len(checked) == 1 and "HW1" in checked[0]


def test_content_time_visible_after_todo_merge():
    todo = DueItem("_1_1", "CEC5000", "CEC5000", "HW2", START, due_text="Due 12/10/26")
    deadline = "Deadline 2026-12-10 at 11:59:59 PM (UTC+8)"
    item = replace(
        PAPER, title="Assignment 2", due_date=START, due_window=None, content_due_text=deadline
    )
    [merged] = due.merge_due_items([todo], [], [item])
    assert merged.due_text == todo.due_text
    assert deadline in due.build_due_markdown([_PAPER_COURSE], [merged], today=START)
    assert merged.content_due_text == deadline


# 合并后保留提交要求和截止依据


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize(
    "case",
    ["entry", "body", "window", "step", "rule", "truncated", "recovered", "edited"],
)
def test_recheck_protects_new_content(cli, command, courses, tmp_path, monkeypatch, case):
    """旧任务触发复查。首读见到的新论文必须与旧论文一起完整出现，不能跨次拼接。"""
    course = courses[1]
    old = paper_entry(course)
    paper = replace(
        old,
        content_id="_766_1",
        title="课程论文",
        body_text=old.body_text.replace(
            "字数不低于2000字", "请提交论文，字数不低于2000字，格式为WORD文档"
        ),
    )
    body = paper.body_text
    revised = {
        "body": "",
        "window": body.replace("2026年12月10-11日", "2026年12月10日"),
        "step": body.replace("请在提交纸质版前上传电子版。", ""),
        "rule": body.replace("请提交论文，字数不低于2000字，格式为WORD文档。", ""),
        "truncated": body.replace("字数不低于2000字，", ""),
        "edited": body.replace("2000字", "3000字").replace("10-11日", "12-13日"),
    }.get(case, body)
    path = tmp_path / "due.md"
    assert due.write_due_markdown(path, courses, parse_content_tasks([old], course))
    path.write_text(path.read_text(encoding="utf-8") + "\n手写笔记\n", encoding="utf-8")
    before = file_snapshot(path)
    second = [old] if case == "entry" else [old, replace(paper, body_text=revised)]
    snapshots = iter([[paper], second])

    def read(page, c, **kwargs):
        return ContentScan(entries=next(snapshots) if c == course else [], pages=1)

    monkeypatch.setattr(service.content, "scan_content_tree", read)
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert [c["content_rechecks"] for c in data["due_coverage"]] == [0, 1]
    coverage = data["due_coverage"][1]
    items = data["items" if command == "due" else "due_items"]
    if case in {"recovered", "edited"}:
        assert data["due_complete"] and data["due_file_status"] == "written"
        assert not coverage["content_errors"]
        assert {i["content_id"] for i in items} == {"_765_1", "_766_1"}
        text = path.read_text(encoding="utf-8")
        assert "手写笔记" in text
        if case == "edited":
            assert "3000字" in text and "2026-12-12 至 2026-12-13" in text
    else:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert any("_766_1" in error for error in coverage["content_errors"])
        assert file_snapshot(path) == before
        [preview] = items
        assert preview["content_id"] == "_766_1"
        assert preview["due_window"] == {"start": "2026-12-10", "end": "2026-12-11"}
        assert len(preview["deliverables"]) == 2 and "2000字" in preview["requirements"][0]


_ELECTRONIC = "请于2026年12月27日17:00前上传电子版。"
_PRINTED = "纸质版请于2026年12月28-29日提交。"
_PAPER_CLOCK = "请于2026年12月27日18:00前提交纸质版。"


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("source", ["todo", "announcement"])
@pytest.mark.parametrize(
    ("before", "after", "window", "complete"),
    [
        ("27 17:00", "27", False, False),
        ("27 17:00:30", "27 17:00", False, False),
        ("28 17:00", "", True, False),
        ("28", "", True, False),
        ("27 17:00", "27 19:00", False, True),
        ("28 17:00", "29", True, True),
    ],
)
def test_content_keeps_precise_merged_deadline(
    command,
    source,
    before,
    after,
    window,
    complete,
    cli,
    courses,
    tmp_path,
    monkeypatch,
    fixed_scan_day,
):
    """正文只写单日或区间。其他来源补出的确切截止日和同日时刻不得无声消失。"""
    course = courses[0]
    title = "Assignment 1"
    body = _PRINTED if window else _ELECTRONIC.replace("17:00", "")
    entry = replace(paper_entry(course), title=title, body_text=body)
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(pages=1, entries=[entry] if c == course else []),
    )

    def scan(value):
        day, _, clock = value.partition(" ")
        if source == "todo":
            rows = [{"title": title, "due_text": f"Due 12/{day}/2026 {clock}"}] if day else []
            monkeypatch.setattr(
                scraper,
                "scrape_due_items",
                lambda p, c, console: scraper.parse_due_entries(rows, c) if c == course else [],
            )
        else:
            notice = dict(
                title=title,
                posted_to=course.title,
                posted_on="December 11, 2026",
                body_markdown=f"{title} is due December {day}, 2026"
                + (f" at {clock}" if clock else "")
                + ".",
            )
            monkeypatch.setattr(
                scraper, "scrape_announcement_entries", lambda p: [notice] if day else []
            )
        result = cli(["--json", command, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        [item] = data["items" if command == "due" else "due_items"]
        assert item["content_id"] == entry.content_id
        return data, item

    data, original = scan(before)
    assert data["due_file_status"] == "written"
    assert original["due_date"] == "2026-12-" + before[:2]
    assert original["due_time"] == (before[3:] or None)
    path = tmp_path / "due.md"
    snapshot = file_snapshot(path)
    data, preview = scan(after)
    assert data["due_complete"] is complete
    assert data["due_file_status"] == ("written" if complete else "skipped_incomplete")
    coverage = data["due_coverage"][0]
    assert coverage["page_retries"] == int(not complete and source == "todo")
    assert coverage["announcement_rechecks"] == int(not complete and source == "announcement")
    assert coverage["content_rechecks"] == 0
    assert preview["due_date"] == ("2026-12-" + after[:2] if after else None)
    assert preview["due_time"] == (after[3:] or None)
    if not complete:
        assert file_snapshot(path) == snapshot
    assert scan(after if complete else before)[0]["due_file_status"] == "unchanged"


@pytest.mark.parametrize("source", ["todo", "announcement"])
def test_content_clock_does_not_trigger_external_retry(source, tmp_path, courses):
    course = courses[0]
    entry = replace(paper_entry(course), title="Assignment 1", body_text=_ELECTRONIC)
    [task] = parse_content_tasks([entry], course)
    day = date(2026, 12, 27)
    external = DeadlineEvidence(source, day, "Dec 27, 2026")
    item = resolve_deadline(task, external)
    path = tmp_path / "due.md"
    assert write_due_markdown(path, courses, [item])
    previous = due.pending_todos(path).get(course.bb_id)
    assert previous is None or not previous.recheck_source(source, [])


def test_remaining_content_conflict_cannot_hide_lost_clock(tmp_path, courses):
    path = tmp_path / "due.md"
    entry = replace(paper_entry(courses[0]), body_text=_ELECTRONIC.replace("17:00", ""))
    [task] = parse_content_tasks([entry], courses[0])
    day = date(2026, 12, 27)
    todo = DeadlineEvidence("todo", day, "Dec 27, 2026", "17:00")
    notice = DeadlineEvidence("announcement", day, "Dec 27, 2026", "18:00")
    old = resolve_deadline(task, todo, notice)
    assert old.date_conflict and write_due_markdown(path, courses, [old])
    before = file_snapshot(path)
    revised = resolve_deadline(
        task, replace(todo, time=""), replace(notice, day=day.replace(day=28))
    )
    assert revised.date_conflict and not write_due_markdown(path, courses, [revised])
    assert file_snapshot(path) == before


@pytest.mark.parametrize(
    ("day", "todo", "announcement", "complete"),
    [
        (27, "", "", False),
        (27, "", "18:00", False),
        (27, "18:00", "18:00", False),
        (27, "19:00:45", "19:00", True),
        (28, "", "", True),
    ],
)
def test_content_conflict_needs_original_clock_precision(
    tmp_path, courses, day, todo, announcement, complete
):
    """解决冲突时，同日不能因时刻字段丢失而合并，真实改期允许只写新日期。"""
    course = courses[0]
    path = tmp_path / "due.md"

    def merged(day, left, right):
        date_text = f"2026年12月{day}日"
        entry = replace(paper_entry(course), body_text=f"请于{date_text}前上传电子版。")
        [item] = parse_content_tasks([entry], course)
        return resolve_deadline(
            item,
            DeadlineEvidence("todo", date(2026, 12, day), date_text, left),
            DeadlineEvidence("announcement", date(2026, 12, day), date_text, right),
        )

    old = merged(27, "17:00:30", "18:00")
    assert old.date_conflict and write_due_markdown(path, courses, [old])
    before = file_snapshot(path)
    new = merged(day, todo, announcement)
    assert not new.date_conflict
    status = due.update_due_markdown(path, courses, [new])
    assert status.value == ("written" if complete else "skipped_incomplete")
    if not complete:
        assert file_snapshot(path) == before


@pytest.mark.parametrize("text", ["Due TBD", "Due: No Due Date"])
def test_undated_todo_does_not_block_new_delivery_window(tmp_path, courses, text):
    course = courses[0]
    path = tmp_path / "due.md"
    tasks = []
    for body in (_ELECTRONIC, _ELECTRONIC + _PRINTED):
        [item] = parse_content_tasks([replace(paper_entry(course), body_text=body)], course)
        tasks.append(resolve_deadline(item, DeadlineEvidence("todo", None, text)))
    old, revised = tasks
    assert old.due_time == "17:00" and not revised.due_date
    assert write_due_markdown(path, courses, [old])
    assert due.update_due_markdown(path, courses, [revised]).value == "written"
    assert due.update_due_markdown(path, courses, [revised]).value == "unchanged"


@pytest.mark.parametrize(
    "body",
    [
        "请于2026年12月27日17:00前提交纸质版和电子版。",
        "电子版与纸质版请于2026年12月27日17:00前提交。",
        "请于2026年12月27日17:00前上传电子版并提交纸质版。",
        "Please submit a hard copy and a digital copy by Dec 27, 2026 at 17:00.",
        "Submit the soft copy and the hard copy by December 27, 2026 at 17:00.",
        "请于2026年12月26日16:00前提交纸质版和电子版，现延期至2026年12月27日17:00。",
    ],
)
def test_shared_copy_deadline_preserves_both_channels(body):
    [task] = parse_content_tasks([_entry("期末论文", body)], _COURSE, today=_TODAY)
    assert task.content_snapshot
    steps = task.content_snapshot.steps
    assert len(steps) == 2 and {s.channel for s in steps} == {"纸质版", "电子版"}
    assert all(s.day == date(2026, 12, 27) and s.time == "17:00" for s in steps)
    assert len(task.deadline_evidence) == len(task.deliverables) == 1
    assert task.due_time == "17:00" and not task.date_conflict


@pytest.mark.parametrize(
    "text,channels,times",
    [
        ("电子版和纸质版请分别在2026年12月27日和12月28日提交。", ("电子版", "纸质版"), ("", "")),
        (
            "请于2026年12月27日17:00和12月28日18:00分别提交纸质版和电子版。",
            ("纸质版", "电子版"),
            ("17:00", "18:00"),
        ),
        (
            "Please submit a digital copy and a hard copy by December 27 and December 28, 2026, respectively.",
            ("电子版", "纸质版"),
            ("", ""),
        ),
        ("请在2026年12月27日和12月28日提交电子版和纸质版。", ("", ""), ("", "")),
    ],
)
def test_copy_date_list_requires_explicit_order(text, channels, times):
    [item] = parse_content_tasks([_entry("期末论文", text)], _COURSE, today=_TODAY)
    assert item.needs_review and item.date_conflict and not item.due_date
    assert item.content_snapshot
    assert [(s.channel, s.day.day, s.time) for s in item.content_snapshot.steps] == [
        (channels[0], 27, times[0]),
        (channels[1], 28, times[1]),
    ]
    assert len(item.deadline_evidence) == 2 and item.content_due_text in text
    assert all(e.text == item.content_due_text for e in item.deadline_evidence)
    assert [e.day for e in saved_content_deadlines(item.content_due_text, _TODAY)] == [
        date(2026, 12, 27),
        date(2026, 12, 28),
    ]


@pytest.mark.parametrize(
    ("body", "day", "end", "clock"),
    [
        ("请于2026年12月27日17:00前上传电子版，纸质版请于2026年12月28-29日提交。", 28, 29, ""),
        ("纸质版请于2026年12月28-29日提交，电子版请于2026年12月27日17:00前上传。", 28, 29, ""),
        (
            "请于2026年12月27日17:00前上传电子版并于2026年12月28日18:00前提交纸质版。",
            28,
            None,
            "18:00",
        ),
        ("请于2026年12月27日17:00前上传电子版，18:00前提交纸质版。", 27, None, "18:00"),
        (
            "Submit a digital copy by Dec 27, 2026 at 17:00 and a hard copy by Dec 28-29, 2026.",
            28,
            29,
            "",
        ),
        (
            "Submit a hard copy by Dec 28, 2026 and a digital copy by Dec 27, 2026 at 17:00.",
            28,
            None,
            "",
        ),
    ],
)
def test_copy_specific_deadlines_do_not_cross_channels(body, day, end, clock):
    [task] = parse_content_tasks([_entry("期末论文", body)], _COURSE, today=_TODAY)
    assert task.content_snapshot
    steps = task.content_snapshot.steps
    assert len(steps) == 2
    assert {(s.channel, s.day.day, s.end and s.end.day, s.time) for s in steps} == {
        ("电子版", 27, None, "17:00"),
        ("纸质版", day, end, clock),
    }
    assert task.needs_review and not task.due_time
    assert all(part in body for part in task.content_due_text.split(" / "))
    assert all(e.text in body for e in task.deadline_evidence)


@pytest.mark.parametrize(
    "body",
    [
        "请在提交纸质版前于2026年12月27日17:00前上传电子版。",
        "请于2026年12月27日17:00前上传电子版，成绩以纸质版为准。",
        "请于2026年12月27日17:00前上传电子版，无需提交纸质版。",
        "Before submitting the hard copy, upload a digital copy by Dec 27, 2026 at 17:00.",
    ],
)
def test_referenced_copy_does_not_borrow_deadline(body):
    [task] = parse_content_tasks([_entry("期末论文", body)], _COURSE, today=_TODAY)
    assert task.content_snapshot
    [step] = task.content_snapshot.steps
    assert step.channel == "电子版" and step.day == date(2026, 12, 27) and step.time == "17:00"


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize(
    ("first", "second", "missing"),
    [
        ("请提交签字扫描件，附上学号。", "", "正文"),
        ("请提交不少于2000字的WORD文档。", "请提交WORD文档。", "字数"),
        (_ELECTRONIC + _PRINTED, _ELECTRONIC + "纸质版请提交。", "纸质版"),
        (_ELECTRONIC, _ELECTRONIC + _PRINTED, ""),
        (_ELECTRONIC + _PAPER_CLOCK, _ELECTRONIC.replace("17:00", "18:00") + _PAPER_CLOCK, ""),
    ],
)
def test_content_recheck_before_display_merge(
    cli, command, courses, tmp_path, monkeypatch, first, second, missing
):
    """旧作业带动同课复查。电子版、纸质版的日期在展示时可能合并，也可能只保留原文。"""
    course = courses[1]
    old = paper_entry(course)
    current = replace(old, content_id="_766_1", title="课程论文", body_text=first)
    path = tmp_path / "due.md"
    assert due.write_due_markdown(path, courses, parse_content_tasks([old], course))
    path.write_text(path.read_text(encoding="utf-8") + "\n手写笔记\n", encoding="utf-8")
    prior = file_snapshot(path)
    reads = iter([[current], [old, replace(current, body_text=second)]])

    def read(page, c, **kwargs):
        return ContentScan(entries=next(reads) if c == course else [], pages=1)

    monkeypatch.setattr(service.content, "scan_content_tree", read)
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    coverage = data["due_coverage"][1]
    assert coverage["content_rechecks"] == 1
    items = data["items" if command == "due" else "due_items"]
    task = next(t for t in items if t["content_id"] == current.content_id)
    assert "content_snapshot" not in task
    if missing:
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert any(current.content_id in e and missing in e for e in coverage["content_errors"])
        assert file_snapshot(path) == prior
        assert items == [task]
        assert task == parse_content_tasks([current], course)[0].as_dict()
    else:
        assert data["due_complete"] and data["due_file_status"] == "written"
        assert not coverage["content_errors"]
        assert {i["content_id"] for i in items} == {old.content_id, current.content_id}
        text = path.read_text(encoding="utf-8")
        assert "手写笔记" in text and len(task["deliverables"]) == 2
        if _PRINTED in second:
            assert "17:00" in text and "28-29日" in text and task["needs_review"]
        else:
            assert task["due_time"] == "18:00" and not task["date_conflict"]
            assert "17:00" not in text


@pytest.mark.parametrize(
    ("before", "after", "reduced"),
    [
        ("请提交不少于2000字的WORD文档。", "请用WORD文档提交，字数不低于3000字。", False),
        ("Submit a 1,500 word PDF.", "Submit a PDF.", True),
        (_PRINTED, _PRINTED + _ELECTRONIC, False),
        (_ELECTRONIC + _PRINTED, _PRINTED + _ELECTRONIC.replace("17:00", ""), True),
        (_ELECTRONIC + _PRINTED, _PRINTED.replace("2026年", "") + _ELECTRONIC, True),
        (_ELECTRONIC + _PRINTED, _PRINTED.replace("28-29", "29-30") + _ELECTRONIC, False),
        (_ELECTRONIC + _PRINTED, _PRINTED.replace("28-29", "28") + _ELECTRONIC, True),
        (_ELECTRONIC + _PAPER_CLOCK, _PAPER_CLOCK + _ELECTRONIC.replace("17:00", ""), True),
    ],
)
def test_content_recheck_preserves_step_and_constraint_types(before, after, reduced):
    def task(body):
        return parse_content_tasks([replace(paper_entry(_COURSE), body_text=body)], _COURSE)[0]

    assert scan_content.content_reduced(task(before), task(after)) is reduced


@pytest.mark.parametrize(
    ("after", "reduced"),
    [
        ("请于2026年12月27日17:00前上传电子版。", True),
        ("请于2026年12月27日前上传电子版。", True),
        ("请在第13周课堂上提交电子版。", True),
        ("请于12月27日17:00:36前上传电子版。", True),
        ("请于2026年12月27日19:30:15前上传电子版。", False),
        ("请于2026年12月28日前上传电子版。", False),
    ],
)
def test_recheck_keeps_first_clock_precision(after, reduced):
    paper = paper_entry(_COURSE)

    def parse(body):
        [item] = parse_content_tasks([replace(paper, body_text=body)], _COURSE, today=_TODAY)
        return item

    first = parse("请于2026年12月27日17:00:36前上传电子版。")
    assert scan_content.content_reduced(first, parse(after)) is reduced


@pytest.mark.parametrize("day", [27, 28])
def test_recheck_compares_distinct_deadlines_per_entry(day):
    first = "请于2026年12月27日17:00前上传电子版。"
    second = f"请于2026年12月{day}日18:00前提交纸质版。"
    items = [
        parse_content_tasks([replace(paper_entry(_COURSE), body_text=first + suffix)], _COURSE)[0]
        for suffix in (second, second.replace("18:00", ""), "请提交纸质版。")
    ]
    assert items[0].date_conflict and items[0].due_time == ""
    assert all(scan_content.content_reduced(items[0], revised) for revised in items[1:])
    assert not scan_content.content_reduced(items[1], items[0])
    if day == 27:
        moved = replace(paper_entry(_COURSE), body_text=first + second.replace("27日", "28日"))
        [rescheduled] = parse_content_tasks([moved], _COURSE)
        assert not scan_content.content_reduced(items[0], rescheduled)


def test_recheck_retains_provider_and_explicit_window_year():
    paper = paper_entry(_COURSE)
    [task] = parse_content_tasks([paper], _COURSE)
    assert scan_content.content_reduced(task, replace(task, provider="content"))
    assert scan_content.content_reduced(task, replace(task, window_year_inferred=True))
    assert not scan_content.content_reduced(replace(task, provider="content"), task)


@pytest.mark.parametrize("command", ["due", "run"])
def test_retained_instructions_and_real_deadlines_in_preview_and_markdown(
    cli, command, courses, tmp_path, monkeypatch
):
    """复查正文和公告到 JSON、清单，免交步骤和报名截止时间都不能进入任务。"""
    from dataclasses import replace

    lecture, writing = courses
    notices = [
        {
            "posted_to": lecture.title,
            "title": "Assignment 1",
            "body_markdown": (
                "Tutorial registration deadline is December 24, 2026 at 12:00, "
                "and Assignment 1 is due during the tutorial on December 27, 2026 at 18:00."
            ),
        }
    ]
    paper = replace(
        paper_entry(writing),
        body_text=(
            "参考文献应按标准格式标注。无需在12月23日12:00前提交纸质版，"
            "请在2026年12月27日18:00前上传电子版。"
        ),
    )
    slides = ContentEntry(
        lecture.bb_id,
        "_300_1",
        "Final Project Slides",
        "Please submit your slides by December 28, 2026 at 20:00.",
        "",
    )
    monkeypatch.setattr(scraper, "scrape_announcement_entries", lambda p: notices)
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(entries=[paper if c == writing else slides], pages=1),
    )
    args = ["--json", command, "--root", str(tmp_path)]
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert data["due_complete"] and not data["review_count"] and not data["date_conflicts"]
    items = data["items" if command == "due" else "due_items"]
    assert len(items) == 3
    assert {i["title"]: (i["due_date"], i["due_time"]) for i in items} == {
        "期末论文": ("2026-12-27", "18:00"),
        "Assignment 1": ("2026-12-27", "18:00"),
        "Final Project Slides": ("2026-12-28", "20:00"),
    }
    md = (tmp_path / "due.md").read_text(encoding="utf-8")
    assert md.count("\n- [ ] **") == 3
    assert [s for s in md.splitlines() if s.startswith("  - [ ]")] == [
        "  - [ ] 请在2026年12月27日18:00前上传电子版"
    ]
    assert "registration" not in md and "12:00" not in md
    assert "参考文献应按标准格式标注" in md
    assert cli(args).json()["due_file_status"] == "unchanged"


# 公告中的学生交付与教师资料

_NOTICE_COURSE = Course("_1_1", "TST1001")
_NOTICE_DUE = date(2026, 12, 27)


def _markdown_assignment(title, body):
    entry = {"title": title, "body_markdown": body, "posted_on": "November 25, 2026"}
    return parse_announcement_due_items([entry], _NOTICE_COURSE, today=_TODAY)


@pytest.mark.parametrize(
    ("title", "body", "label"),
    [
        ("期末论文", "请在2026年12月27日23:59前通过VeriGuide提交电子版。", "期末论文"),
        (
            "Final Paper",
            "Please submit your final paper via VeriGuide by December 27, 2026, 11:59 PM.",
            "Final Paper",
        ),
        ("Project 1", "Please upload your code by 23:59 on December 27, 2026.", "Project 1"),
        ("Project 1", "Your code must be uploaded by 23:59 on December 27, 2026.", "Project 1"),
        ("通知", "期末论文请于12月27日晚11:59前上传电子版。", "期末论文"),
        ("Reminder", "Please hand in your term paper by Dec. 27 at 23:59.", "term paper"),
        ("论文提交通知", "请在12月27日23:59前上交纸质版。", "论文"),
        ("Final Paper", "Deadline: December 27, 2026 at 23:59.", "Final Paper"),
        ("Final Paper submission", "Submission deadline: December 27, 2026, 23:59.", "Final Paper"),
        ("Final Report", "Please turn in your report by December 27 at 11:59 PM.", "Final Report"),
        ("Reminder", "Final Paper\nDeadline: December 27, 2026 at 23:59.", "Final Paper"),
        ("Final Paper due December 27 at 23:59", "", "Final Paper"),
        ("课程报告", "上传截止时间为12月27日23:59。", "课程报告"),
    ],
)
def test_announced_deliverable_keeps_origin_date_and_clock(title, body, label):
    [item] = _markdown_assignment(title, body)
    assert (item.kind, item.title, item.due_date, item.due_time) == (
        "assignment",
        label,
        _NOTICE_DUE,
        "23:59",
    )
    assert item.sources == ("announcement",) and not item.needs_review
    [stamp] = item.deadline_evidence
    assert stamp.source == "announcement" and "27" in stamp.text
    assert stamp.text in build_due_markdown([_NOTICE_COURSE], [item], today=_TODAY)


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Assignment 1", "No need to submit this assignment by December 27, 2026."),
        ("Assignment 1", "You do not need to upload the code by December 27, 2026."),
        ("Assignment 1", "Do not submit any files before December 27, 2026."),
        ("Assignment 1", "Submission is not required by December 27, 2026."),
        ("Assignment 1", "No submission required. Deadline: December 27, 2026."),
        ("Assignment 1", "无需在2026年12月27日23:59前通过VeriGuide提交电子版。"),
        ("期末论文", "不用提交纸质版，原截止日期为12月27日。"),
        ("Assignment 1", "For example, submit your paper by December 27, 2026."),
        ("Assignment 1", "示例：请在12月27日前上传论文。"),
        ("Assignment 1 example", "Please upload your work by December 27."),
        ("Assignment 1 Solutions", "Submission deadline: December 27, 2026."),
        ("参考答案：作业 1", "请在12月27日前上传。"),
        ("Assignment 1", "Reference solutions will be uploaded on December 27, 2026."),
        ("Assignment 1", "We will upload the solutions by December 27."),
        ("Assignment 1", "I will upload the lecture notes on December 27."),
        ("期末论文", "老师会在12月27日上传讲义。"),
        ("期末论文", "请在12月27日阅读论文。"),
        ("Reminder", "Please upload your photo for registration by December 27."),
        ("Notice", "Please submit your survey by December 27."),
        ("Reminder", "Reminder: the deadline is December 27."),
        ("Final Paper", "A tutorial on how to upload the final paper will be held on December 27."),
        ("Reminder", "A paper was submitted via VeriGuide on December 27."),
    ],
)
def test_exemptions_examples_and_teaching_materials_are_not_tasks(title, body):
    assert not _markdown_assignment(title, body)


@pytest.mark.parametrize(
    "body",
    [
        "No need to submit the printed copy by December 20. Please upload the PDF by December 27, 2026 at 18:00.",
        "Please upload the PDF by December 27 at 18:00, but do not submit the hard copy by December 29.",
        "示例：请在12月20日前提交。请于12月27日18:00前上传电子版。",
        "不需要在12月20日前提交纸质版，但请于12月27日18:00前提交电子版。",
        "Submit your answers by December 27 at 18:00. Sample answers will be posted December 28.",
    ],
)
def test_mixed_notice_keeps_only_required_delivery(body):
    [item] = _markdown_assignment("Assignment 1", body)
    assert (item.title, item.due_date, item.due_time) == ("Assignment 1", _NOTICE_DUE, "18:00")
    assert not item.needs_review
    assert len(item.deadline_evidence) == 1


def test_unlabelled_notices_keep_separate_reviewable_evidence():
    entries = [
        {"title": "Reminder", "body": f"Please upload your {obj} by December 27 at 18:00."}
        for obj in ("code", "slides")
    ]
    items = parse_announcement_due_items([*entries, entries[0]], _NOTICE_COURSE, today=_TODAY)
    tasks = merge_due_items([], items)
    assert len(tasks) == 2 and len({t.title for t in tasks}) == 2
    for task, notice in zip(tasks, entries, strict=True):
        assert task.needs_review and task.kind == "assignment"
        assert task.due_date == _NOTICE_DUE and task.due_time == "18:00"
        assert task.deadline_evidence[0].text == notice["body"]
        assert task.evidence == ("Reminder",)
        assert notice["body"] in build_due_markdown([_NOTICE_COURSE], [task], today=_TODAY)


def test_unnamed_submission_does_not_leak_link_parameters():
    [item] = _markdown_assignment(
        "Reminder",
        "Submit your PDF via [VeriGuide](https://example.invalid/?secret=1) by December 27, 2026.",
    )
    assert item.needs_review and item.due_date == _NOTICE_DUE
    assert "secret" not in str(item.as_dict()) and "VeriGuide" in item.deadline_evidence[0].text


@pytest.mark.parametrize(
    "body",
    [
        "Students need not submit the assignment by December 27.",
        "Assignment 1 is not due on December 27.",
        "Solution to Assignment 1: upload your file by December 27.",
        "Assignment 1 solutions: please submit the worksheet by December 27.",
        "Submission of coursework is optional by December 27.",
        "无需于12月27日前提交课程论文。",
        "期末论文不要求提交，原定截止日期12月27日。",
        "无需在12月27日前交电子版。",
        "参考解答：请于12月27日提交作业。",
        "You don't need to hand in your work by December 27.",
        "There is no deadline on December 27.",
    ],
)
def test_more_exemption_and_solution_phrases(body):
    assert not _markdown_assignment("Assignment 1", body)


@pytest.mark.parametrize(
    "body",
    [
        "Please do not forget to submit by December 27.",
        "Please refer to the example and submit your own code by December 27.",
        "Please submit your own solution by December 27.",
        "Please use the template and upload the file by December 27.",
        "Please use the reference solutions as a guide and submit the report by December 27.",
        "请于12月27日前交电子版。",
        "请参考示例，在12月27日前上传自己的报告。",
    ],
)
def test_positive_request_is_not_an_exemption_or_a_sample(body):
    [item] = _markdown_assignment("Assignment 1", body)
    assert item.title == "Assignment 1" and item.due_date == _NOTICE_DUE


@pytest.mark.parametrize("prefix", ["Please upload your code", "请提交电子版"])
def test_unnamed_delivery_with_separate_deadline(prefix):
    [item] = _markdown_assignment("Reminder", f"{prefix}\nDeadline: December 27, 2026 at 18:00.")
    assert item.needs_review and item.due_date == _NOTICE_DUE and item.due_time == "18:00"
    assert prefix in item.deadline_evidence[0].text


def test_multiple_papers_in_the_same_notice_are_distinct():
    items = _markdown_assignment(
        "Deadlines", "Term paper due December 27. Final report due December 28."
    )
    assert [(t.title, t.due_date) for t in items] == [
        ("Term paper", _NOTICE_DUE),
        ("Final report", date(2026, 12, 28)),
    ]


@pytest.mark.parametrize("reverse", [False, True])
def test_project_video_and_report_with_explicit_destination(reverse):
    entries = [
        {
            "title": "Course Project Guidelines",
            "body": "State your contributions in your final report.\nSubmit an introduction video by November 15. The defense will be on November 16. The final report is due December 27.",
        },
        {
            "title": "Course Project Submission Deadlines",
            "body": "- Video Demo — November 15, 2026. Submit your video demo now.\n- Final Report — December 27, 2026. A separate submission link will follow.",
        },
        {
            "title": "Course Project Report and Code",
            "body": "Submit under the assignment “Course Project – Final Report and Code”.\nDeadline: December 27, 2026, at 22:59. Late work receives partial credit.",
        },
    ]
    if reverse:
        entries.reverse()
    tasks = parse_announcement_due_items(entries, _NOTICE_COURSE, today=_TODAY)
    assert len(tasks) == 2
    video = next(t for t in tasks if t.due_date == date(2026, 11, 15))
    assert video.needs_review and "视频" in video.title and not video.date_conflict
    assert {"video demo", "introduction video"} == {
        label
        for label in ("video demo", "introduction video")
        if any(label in e.text.lower() for e in video.deadline_evidence)
    }
    report = next(t for t in tasks if t.due_date == _NOTICE_DUE)
    assert report.title == "Course Project – Final Report and Code"
    assert report.due_time == "22:59" and not report.needs_review
    assert any("Late work" in e.text for e in report.deadline_evidence)
    assert all(e.day == _NOTICE_DUE for e in report.deadline_evidence)


def test_named_project_reports_must_not_merge_by_date_alone():
    entries = [
        {"title": "Course Project", "body": "The final report is due December 27."},
        {
            "title": "Final Project",
            "body": "Submit under the assignment “Final Project – Final Report and Code”.\nDue December 27.",
        },
    ]
    tasks = parse_announcement_due_items(entries, _NOTICE_COURSE, today=_TODAY)
    assert len(tasks) == 2


def test_separate_project_video_remains_independent_of_generic_same_day_entry():
    from bb_sync.blackboard.models import DueItem

    [notice] = _markdown_assignment(
        "Final Project Guidelines", "Submit an introduction video by December 27."
    )
    entry = DueItem(
        _NOTICE_COURSE.bb_id,
        _NOTICE_COURSE.code,
        _NOTICE_COURSE.title,
        "Final Project",
        _NOTICE_DUE,
        content_id="_55_1",
        sources=("content",),
    )
    assert notice.needs_review and not notice.content_id
    assert len(merge_due_items([], [notice], [entry])) == 2


def test_project_report_does_not_lend_its_name_to_video():
    items = _markdown_assignment(
        "Final Project Guidelines",
        "Your individual grade depends on the final report.\nPlease submit your introduction video by December 27.",
    )
    assert len(items) == 1 and "视频" in items[0].title and items[0].needs_review


@pytest.mark.parametrize(
    ("title", "body", "expected", "day", "clock"),
    [
        (
            "Assignment 1",
            "Assignment 1 is not due on December 27, 2026 but is due on December 29, 2026 at 17:00.",
            "Assignment 1",
            29,
            "17:00",
        ),
        (
            "Assignment 1",
            "No deadline extensions will be granted for Assignment 1 due December 29, 2026 at 17:00.",
            "Assignment 1",
            29,
            "17:00",
        ),
        (
            "Assignment 1",
            "You do not need to submit a hard copy and should upload the PDF by December 27, 2026.",
            "Assignment 1",
            27,
            "",
        ),
        (
            "Assignment 1",
            "Please submit the PDF. No need to submit a hard copy by December 25. Deadline: December 27.",
            "Assignment 1",
            27,
            "",
        ),
        (
            "Assignment 1",
            "No need to submit the printed copy. PDF due December 27.",
            "Assignment 1",
            27,
            "",
        ),
        (
            "Assignment 1",
            "Please submit your answer by December 27. For example, you can submit the draft by December 26.",
            "Assignment 1",
            27,
            "",
        ),
        (
            "Assignment 1",
            "I will post the upload link on December 23 and you should submit your solutions by December 27.",
            "Assignment 1",
            27,
            "",
        ),
        (
            "Assignment 1 - Submit your solution",
            "Please submit your solution by December 27, 2026.",
            "Assignment 1",
            27,
            "",
        ),
        (
            "Assignment 1",
            "Submit your Assignment 1 solutions by December 29, 2026 at 17:00.",
            "Assignment 1",
            29,
            "17:00",
        ),
        (
            "Assignment 1 Solutions",
            "Please submit Assignment 1 by December 27, 2026. Assignment 2 is due December 28, 2026 at 17:00.",
            "Assignment 2",
            28,
            "17:00",
        ),
        (
            "Assignment 1",
            "Assignment 1 solutions are attached and Assignment 2 is due December 28.",
            "Assignment 2",
            28,
            "",
        ),
        (
            "期末论文",
            "无需在2026年12月27日23:59前交论文，请在2026年12月29日17:00前提交电子版。",
            "期末论文",
            29,
            "17:00",
        ),
    ],
)
def test_deadline_belongs_to_required_clause(title, body, expected, day, clock):
    [item] = _markdown_assignment(title, body)
    assert (item.title, item.due_date, item.due_time) == (expected, date(2026, 12, day), clock)
    assert not item.needs_review and not item.date_conflict


@pytest.mark.parametrize(
    ("title", "body"),
    [
        (
            "Assignment 1 Solutions",
            "Please submit Assignment 1 by December 27, 2026. Assignment 2 solutions will be posted on December 28, 2026.",
        ),
        (
            "Assignment 1: Submission Template",
            "Download the submission template on December 27, 2026.",
        ),
        (
            "Assignment 1: Submission Template",
            "The submission template is available on December 27.",
        ),
        ("Assignment 1", "No submission required. Submission deadline: December 27, 2026."),
        ("Assignment 1", "No need to submit a hard copy. Hard copy deadline: December 27."),
        (
            "Assignment 1",
            "Please submit a hard copy. No need to submit a hard copy. Deadline: December 27.",
        ),
        ("Assignment 1", "Do not upload a PDF. PDF due December 27."),
        (
            "Assignment 1",
            "For example, you can submit a ZIP file. Submission deadline: December 27.",
        ),
        ("Assignment 1", "No deadline extensions after December 28, 2026."),
        ("Assignment 1", "The upload link will be posted on December 27, 2026."),
        ("Assignment 1", "I will post the upload link on December 27, 2026."),
        ("期末论文", "老师将在12月27日发布提交链接。"),
        ("期末论文", "请勿在2026年12月27日前交报告。"),
    ],
)
def test_teacher_materials_and_waivers_do_not_revive_original_due_date(title, body):
    assert not _markdown_assignment(title, body)


@pytest.mark.parametrize(
    "tail",
    [
        "",
        " A separate submission link will be posted later.",
        " The upload link will be posted on December 25, 2026 at 11:00.",
    ],
)
def test_submission_deadline_list_does_not_depend_on_the_link_notice(tail):
    line = "- Final Report — Sunday, December 27, 2026."
    [item] = _markdown_assignment("Final Project Groups and Submission Deadlines", line + tail)
    assert item.title == "Final Project · Final Report"
    assert item.due_date == _NOTICE_DUE and not item.due_time and not item.needs_review
    [stamp] = item.deadline_evidence
    assert line in stamp.text
    if "later" in tail:
        assert stamp.text == line + tail
    assert "December 25" not in stamp.text


@pytest.mark.parametrize(
    ("title", "text"),
    [
        ("Final Project Materials", "- Final Report — Sunday, December 27, 2026."),
        (
            "Final Project Submission Deadlines",
            "- Final Report — the upload link will be posted on December 27.",
        ),
        (
            "Final Project Submission Deadlines",
            "- Final Report — no need to submit by December 27.",
        ),
        ("Final Project Submission Deadlines", "- Final Report — sample available December 27."),
    ],
)
def test_material_dates_never_inherit_a_deadline_heading(title, text):
    assert not _markdown_assignment(title, text)


# 公告中的编号、项目阶段与交付物


def _plain_assignment(title, body):
    notice = {"title": title, "body": body, "posted_on": "November 25, 2026"}
    return parse_announcement_due_items(
        [notice], Course("_1_1", "TST1001"), today=date(2026, 12, 25)
    )


@pytest.mark.parametrize("name", ["Assignment 2", "HW2", "Problem Set 3", "Lab 4", "作业二"])
@pytest.mark.parametrize("separator", ["\n", " "])
def test_number_after_quoted_destination(name, separator):
    rows = _plain_assignment(
        "Homework Updates",
        f"Submit under the assignment “Assignment 1” by December 26.{separator}"
        f"{name} is due December 28 at 17:00.",
    )
    assert [(r.title, r.due_date, r.due_time) for r in rows] == [
        ("Assignment 1", date(2026, 12, 26), ""),
        (name, date(2026, 12, 28), "17:00"),
    ]
    assert all(not r.date_conflict and len(r.deadline_evidence) == 1 for r in rows)


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        (
            "Tasks",
            "Please submit Assignment 1 and Assignment 2 by December 27.",
            ["Assignment 1", "Assignment 2"],
        ),
        ("Tasks", "Please submit HW1, HW2 and HW3 by December 27.", ["HW1", "HW2", "HW3"]),
        ("作业通知", "请于12月27日前提交作业一和作业二。", ["作业一", "作业二"]),
        (
            "Assignment 1 and Assignment 2",
            "Both assignments are due December 27.",
            ["Assignment 1", "Assignment 2"],
        ),
        (
            "Homework 1 & Homework 2",
            "Both assignments are due December 27.",
            ["Homework 1", "Homework 2"],
        ),
        ("Assignment 1 and Assignment 2", "Assignment 2 is due December 27.", ["Assignment 2"]),
        (
            "Homework",
            "Review Assignment 1 before you submit Assignment 2 by December 27.",
            ["Assignment 2"],
        ),
        (
            "Homework",
            "Please submit Assignment 1 based on Assignment 2 by December 27.",
            ["Assignment 1"],
        ),
        (
            "Project 1",
            "Submit your video under the assignment “Project 1” by December 27.",
            ["Project 1"],
        ),
        (
            "Project 1",
            "Submit under the assignment “Project 1”.\nDeadline: December 27.",
            ["Project 1"],
        ),
        (
            "Project 1",
            "Submit the report and video under the assignment “Final Files” by December 27.",
            ["Final Files"],
        ),
        ("Project 1 Part A", "Deadline: December 27.", ["Project 1 - Part A"]),
        ("Project 1 - Part B", "Deadline: December 27.", ["Project 1 - Part B"]),
        (
            "Project 1 Part II",
            "Please submit your final report by December 27.",
            ["Project 1 - Part 2 · final report"],
        ),
        (
            "Final Project - Part 1",
            "Submit your final report by December 27.",
            ["Final Project - Part 1 · final report"],
        ),
        (
            "Final Project Part II",
            "Submit your final report by December 27.",
            ["Final Project - Part 2 · final report"],
        ),
        (
            "Final Project Part II",
            "Submit one ZIP file (report PDF, analysis.json and code) by December 27.",
            ["Final Project - Part 2"],
        ),
        (
            "Final Project Part II",
            "Submit one ZIP file (final report and video) by December 27.",
            ["Final Project - Part 2"],
        ),
    ],
)
def test_shared_deadline_and_distinct_names(title, body, expected):
    items = _plain_assignment(title, body)
    assert [i.title for i in items] == expected
    assert all(i.due_date == date(2026, 12, 27) and not i.needs_review for i in items)


@pytest.mark.parametrize(
    ("title", "scope"),
    [
        ("Project 1 Guidelines", "Project 1"),
        ("Final Project Part I", "Final Project - Part 1"),
        ("Final Project - Part 2", "Final Project - Part 2"),
        ("Project 1 Part A", "Project 1 - Part A"),
        ("Final Project", "Final Project"),
    ],
)
@pytest.mark.parametrize(
    "body",
    [
        "Please submit your video by December 27.",
        "Submit an introduction video by December 27.",
        "请在12月27日前上传项目视频。",
        "请提交视频，截止日期为12月27日。",
        "Please upload your video.\nDeadline: December 27.",
    ],
)
def test_video_keeps_stage_and_does_not_claim_to_have_an_entry(title, scope, body):
    [video] = _plain_assignment(title, body)
    assert video.title == f"{scope} · 视频提交"
    assert video.needs_review and not video.content_id and not video.date_conflict


@pytest.mark.parametrize(
    "body",
    [
        "You do not need to submit your video by December 27.",
        "On December 27, please watch the video.",
        "I will upload the video by December 27.",
        "无需在12月27日前上传视频。",
        "示例：请于12月27日提交视频。",
    ],
)
def test_video_requires_student_submission(body):
    assert not _plain_assignment("Final Project", body)


def test_report_and_video_with_shared_deadline():
    rows = _plain_assignment(
        "Final Project",
        "Upload your introduction video and your final report to Blackboard by December 27, 2026.",
    )
    assert {r.title for r in rows} == {"Final Project · final report", "Final Project · 视频提交"}
    assert all(r.due_date == date(2026, 12, 27) for r in rows)


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        (
            "Course Project",
            "The project report is due on 27 December 2026 and the video on 29 December 2026.",
            ["Course Project · project report", "Course Project · 视频提交"],
        ),
        (
            "Assignments",
            "Please submit Assignment 1 by December 27 and Assignment 2 by December 29.",
            ["Assignment 1", "Assignment 2"],
        ),
        (
            "Project 1",
            "Submit your video by December 27 and your final report by December 29.",
            ["Project 1 · 视频提交", "Project 1 · final report"],
        ),
    ],
)
def test_different_dates_with_a_shared_action(title, body, expected):
    items = _plain_assignment(title, body)
    assert [(r.title, r.due_date) for r in items] == list(
        zip(expected, [date(2026, 12, 27), date(2026, 12, 29)], strict=True)
    )
    assert all(not r.date_conflict and len(r.deadline_evidence) == 1 for r in items)


def test_late_report_policy_keeps_quoted_destination():
    title = "Reminder: Course Project Report and Code Submission"
    [task] = _plain_assignment(
        title,
        "Submit your report under the assignment “Course Project – Final Report and Code”.\n"
        "The deadline is December 27, 2026 at 23:59. Late report submissions lose marks.",
    )
    assert task.title == "Course Project – Final Report and Code"
    assert "Late report" in task.deadline_evidence[0].text


@pytest.mark.parametrize(
    ("body", "names"),
    [
        (
            "Submit your final report as a ZIP and upload your video separately by December 27, 2026.",
            {"Project 1 · final report", "Project 1 · 视频提交"},
        ),
        (
            "Submit your final report and upload your video by December 27.",
            {"Project 1 · final report", "Project 1 · 视频提交"},
        ),
        (
            "Submit your final report under the assignment “Report” and the video under the assignment “Video” by December 27.",
            {"Report", "Video"},
        ),
        (
            "Submit your final report and video under the assignment “Combined” by December 27.",
            {"Combined"},
        ),
        (
            "Please review the video and submit your final report by December 27.",
            {"Project 1 · final report"},
        ),
        ("请于12月27日前将项目视频上传至Blackboard。", {"Project 1 · 视频提交"}),
        ("视频请于12月27日前提交。", {"Project 1 · 视频提交"}),
        ("Please submit the video as a zip by December 27, 2026.", {"Project 1 · 视频提交"}),
        ("Submit your report and video as a ZIP by December 27.", {"Project 1"}),
        ("One ZIP (final report and video) must be submitted by December 27.", {"Project 1"}),
    ],
)
def test_separate_video_and_combined_entries(body, names):
    tasks = _plain_assignment("Project 1", body)
    assert {t.title for t in tasks} == names
    assert all(t.due_date == date(2026, 12, 27) for t in tasks)


@pytest.mark.parametrize("first", ["", " by December 26"])
def test_coordinated_project_stages(first):
    tasks = _plain_assignment(
        "Project Updates",
        f"Submit Final Project Part 1{first} and Final Project Part 2 by December 28.",
    )
    assert [(t.title, t.due_date) for t in tasks] == [
        ("Final Project - Part 1", date(2026, 12, 26 if first else 28)),
        ("Final Project - Part 2", date(2026, 12, 28)),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "Submit your final report under the assignment “Project 1”. Submit your introduction video by December 27.",
        "请在作业入口“Project 1”提交最终报告。请于12月27日提交视频。",
        "Submit under the assignment “Project 1”. The video is due December 27.",
    ],
)
def test_another_sentence_cannot_lend_its_destination_to_video(body):
    [task] = _plain_assignment("Project 1 Guidelines", body)
    assert task.title == "Project 1 · 视频提交" and task.needs_review


@pytest.mark.parametrize(
    "body",
    [
        "请于2026年12月27日17:00前上传电子版，纸质版请于2026年12月28日提交\n18:00:30",
        "请于2026年12月27日17:00前上传电子版，纸质版请于2026年12月28日提交。现延期至12月29日17:00。",
        "Submit a digital copy by Dec 27, 2026 and submit a hard copy by Dec 28, 2026. "
        "The hard copy deadline has been extended to Dec 29, 2026.",
        # 两种副本经改期落到同一时刻，展示的日期可以合并，但两种交付仍需核对。
        "请于2026年12月29日17:00前上传电子版，纸质版请于2026年12月28日提交。纸质版延期至2026年12月29日17:00。",
    ],
)
def test_saved_steps_recover_final_clock_for_each_copy(body, tmp_path):
    """旧清单的子步骤与时间原文来自同一段正文，回读不能重复计算或丢掉改期。"""
    [item] = parse_content_tasks([_entry("期末论文", body)], _COURSE, today=_TODAY)
    assert item.content_snapshot and len(item.content_snapshot.steps) == 2
    path = tmp_path / "due.md"
    assert write_due_markdown(path, [_COURSE], [item])
    saved = due.pending_content_details(path)[_COURSE.bb_id][item.content_id]
    steps = saved_content_steps(saved.delivery, saved.excerpt, _TODAY, _COURSE.title)
    assert steps == item.content_snapshot.steps
    assert due.update_due_markdown(path, [_COURSE], [item]).value == "unchanged"


def test_saved_steps_keep_copy_absent_from_legacy_excerpt():
    """旧版同日时间摘录只保留一份，仍需从子步骤补回另一种交付。"""
    digital = "请于2026年12月27日17:00前上传电子版"
    printed = "纸质版请于2026年12月27日17:00提交"
    steps = saved_content_steps([f"{digital}，{printed}"], digital, _TODAY, _COURSE.title)
    assert [(s.channel, s.day.day, s.time) for s in steps] == [
        ("电子版", 27, "17:00"),
        ("纸质版", 27, "17:00"),
    ]


_PAIR = "请于2026年12月27日和12月28日分别提交纸质版和电子版"
_EN_PAIR = "Submit a hard copy by December 27, 2026 and a digital copy by December 28, 2026."
_ORIGINAL_STEPS = {("纸质版", 27, ""), ("电子版", 28, "")}


@pytest.mark.parametrize(
    ("body", "revision", "target"),
    [
        (_PAIR, "现延期至2026年12月29日17:00", ""),
        (_PAIR, "提交截止时间统一延期至2026年12月29日17:00", "两份"),
        (_PAIR, "现统一延期至2026年12月29日17:00", "两份"),
        (_PAIR, "纸质版与电子版均延期至2026年12月29日17:00", "两份"),
        (_PAIR, "均延期至2026年12月29日17:00", "两份"),
        (_PAIR, "两份作业均延期至2026年12月29日17:00", "两份"),
        (_PAIR, "纸质版延期至2026年12月29日17:00", "纸质版"),
        (_PAIR, "电子版截止时间改为2026年12月29日17:00", "电子版"),
        (_EN_PAIR, "It has been extended to December 29, 2026 at 17:00.", ""),
        (_EN_PAIR, "Both copies are now due December 29, 2026 at 17:00.", "两份"),
        (_EN_PAIR, "The hard copy has been extended to December 29, 2026 at 17:00.", "纸质版"),
    ],
)
def test_paired_copy_revision_preserves_scope_and_evidence(body, revision, target):
    """只更新明确指向的副本。省略对象的改期保留为独立证据，不能把原期限全部冲掉。"""
    [item] = parse_content_tasks(
        [_entry("期末论文", body + "\n" + revision)], _COURSE, today=_TODAY
    )
    assert item.content_snapshot
    expected = {(c, d, t) for c, d, t in _ORIGINAL_STEPS if target not in {c, "两份"}}
    for c in ("纸质版", "电子版") if target == "两份" else (target,):
        expected.add((c, 29, "17:00"))
    assert {(s.channel, s.day.day, s.time) for s in item.content_snapshot.steps} == expected
    assert {(e.day.day, e.time) for e in item.deadline_evidence if e.day} == {
        (d, t) for _, d, t in expected
    }
    assert body in item.content_due_text and revision in item.content_due_text
    assert any(revision in e.text for e in item.deadline_evidence)
    if target == "两份":
        assert not item.date_conflict and not item.needs_review
        assert (item.due_date, item.due_time) == (date(2026, 12, 29), "17:00")
    else:
        assert item.date_conflict and item.needs_review and item.due_date is None
    steps = []
    restored = saved_content_deadlines(item.content_due_text, _TODAY, steps=steps)
    assert {(s.channel, s.day.day, s.time) for s in steps} == expected
    assert [(e.day, e.time) for e in restored] == [(e.day, e.time) for e in item.deadline_evidence]


@pytest.mark.parametrize(
    "prefix", ["讲座延期至", "答疑时间改为", "考试延期至", "不延期至", "可能改为"]
)
def test_unrelated_change_cannot_revise_copy_pair(prefix):
    text = f"{_PAIR}。{prefix}2026年12月29日17:00。"
    [item] = parse_content_tasks([_entry("期末论文", text)], _COURSE, today=_TODAY)
    assert item.content_snapshot and item.needs_review
    assert {(s.channel, s.day.day, s.time) for s in item.content_snapshot.steps} == _ORIGINAL_STEPS
    assert "29日" not in item.content_due_text


@pytest.mark.parametrize("separator", ["。", "，"])
@pytest.mark.parametrize("second", ["均", "纸质版"])
def test_two_consecutive_copy_revisions(separator, second):
    text = f"{_PAIR}。电子版延期至2026年12月29日17:00{separator}{second}延期至2026年12月30日18:00。"
    [item] = parse_content_tasks([_entry("期末论文", text)], _COURSE, today=_TODAY)
    assert item.content_snapshot
    digital = ("电子版", 30, "18:00") if second == "均" else ("电子版", 29, "17:00")
    assert {(s.channel, s.day.day, s.time) for s in item.content_snapshot.steps} == {
        ("纸质版", 30, "18:00"),
        digital,
    }
    assert item.needs_review == (second != "均")
    assert saved_content_deadlines(item.content_due_text, _TODAY) == tuple(
        replace(e, url="") for e in item.deadline_evidence
    )


def test_repeated_channel_cannot_introduce_another_copy():
    text = _PAIR.replace("电子版", "纸质版") + "。均延期至2026年12月29日17:00。"
    [item] = parse_content_tasks([_entry("期末论文", text)], _COURSE, today=_TODAY)
    assert item.content_snapshot
    assert {s.channel for s in item.content_snapshot.steps} == {"纸质版"}


@pytest.mark.parametrize(
    ("prefix", "revision", "expected"),
    [
        (_PAIR, "，纸质版延期至2026年12月29日17:00", {("电子版", 28), ("纸质版", 29)}),
        (_PAIR, ", 现延期至2026年12月29日17:00", {("纸质版", 27), ("电子版", 28), ("", 29)}),
        (_PAIR, "，均延期至2026年12月29日17:00", {("纸质版", 29), ("电子版", 29)}),
        (
            _EN_PAIR.rstrip("."),
            ", the hard copy has been extended to December 29, 2026 at 17:00.",
            {("电子版", 28), ("纸质版", 29)},
        ),
    ],
)
def test_copy_revision_after_comma(prefix, revision, expected):
    body = prefix + revision
    [item] = parse_content_tasks([_entry("期末论文", body)], _COURSE, today=_TODAY)
    assert item.content_snapshot
    assert {(s.channel, s.day.day) for s in item.content_snapshot.steps} == expected
    assert item.needs_review == (len({d for _, d in expected}) > 1)
    assert any(r.day and r.day.day == 29 and r.time == "17:00" for r in item.deadline_evidence)
    assert body in item.content_due_text
    steps = saved_content_steps(
        list(item.deliverables), item.content_due_text, _TODAY, _COURSE.title
    )
    assert steps == item.content_snapshot.steps
