"""评分列、My Grades 和原生作业详情的读取、交叉核对与回退。"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from itertools import chain, repeat
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright._impl._errors import TargetClosedError
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard import deadlines, scraper
from bb_sync.blackboard.columns import GradeColumn, read_columns
from bb_sync.blackboard.deadlines import read_detail_deadline, read_grade_deadlines
from bb_sync.blackboard.models import (
    BASE,
    ContentScan,
    Course,
    DeadlineEvidence,
    DueItem,
)
from bb_sync.blackboard.retry import PageReader, TransientReadError
from bb_sync.blackboard.status import GRADEBOOK_PATH
from bb_sync.core import due, service
from bb_sync.core.column_plan import plan_columns
from bb_sync.core.content_tasks import parse_content_tasks
from bb_sync.core.deadline_time import resolve_deadline
from bb_sync.core.errors import AuthError, NetworkError, UsageError
from conftest import file_snapshot, native_assignment, paper_entry, raise_timeout

# 分页、课程边界与接口错误

_COURSE = Course("_1_1", "TST1001")
_ROW = {
    "courseId": "_1_1",
    "id": "_2_1",
    "contentId": "_3_1",
    "dueDate": "2026-12-31T16:01:05.000Z",
}


def _columns_page(*rows, **paging):
    page = Mock()
    response = page.context.request.get.return_value
    response.status = 200
    response.headers = {"content-type": "application/json;charset=UTF-8"}
    response.json.return_value = {
        "paging": {"count": len(rows), "offset": 0, "limit": 100, **paging},
        "results": list(rows),
    }
    return page


def test_read_only_grade_columns():
    page = _columns_page(
        _ROW,
        {"courseId": "_1_1", "id": "_4_1"},
        {"courseId": "_1_1", "id": "_5_1", "contentId": "_3_1", "dueDate": None},
        previousPage="",
        nextPage="",
    )
    # 不按内容 ID 去重，同内容对应多列时交由上层回读。
    assert read_columns(page, _COURSE) == [
        GradeColumn(
            "_2_1",
            "_3_1",
            datetime(2027, 1, 1, 0, 1, 5, tzinfo=timezone(timedelta(hours=8))),
            _ROW["dueDate"],
        ),
        GradeColumn("_4_1", "", None, ""),
        GradeColumn("_5_1", "_3_1", None, ""),
    ]
    get = page.context.request.get
    assert get.call_count == 1
    assert get.call_args.args == (f"{BASE}/learn/api/v1/courses/_1_1/gradebook/columns",)
    assert get.call_args.kwargs["max_redirects"] == 0
    assert get.call_args.kwargs["params"] == {"limit": 100}
    assert 0 < get.call_args.kwargs["timeout"] <= 10_000
    get.return_value.dispose.assert_called_once_with()
    assert read_columns(_columns_page(), _COURSE) == []


def test_reject_invalid_course_id_without_request():
    page = _columns_page()
    with pytest.raises(UsageError):
        read_columns(page, Course("_1_1/../_2_1", "TST1001"))
    page.context.request.get.assert_not_called()


@pytest.mark.parametrize(
    "paging",
    [
        {"count": 2},
        {"count": True},
        {"offset": 1},
        {"limit": 1},
        {"limit": "100"},
        {"totalCount": 2},
        {"previousPage": "prev"},
        {"nextPage": "https://example.org"},
    ],
)
def test_incomplete_page_never_follows_links(paging):
    page = _columns_page(_ROW, **paging)
    with pytest.raises(NetworkError):
        read_columns(page, _COURSE)
    assert page.context.request.get.call_count == 1


@pytest.mark.parametrize(
    "extra",
    [
        _ROW,
        {"courseId": "_4_1", "id": "_5_1"},
        {"courseId": "_1_1", "id": "_5_1", "contentId": "_3_1?mode=edit"},
        {"courseId": "_1_1", "id": "bad"},
        {"id": "_5_1"},
        None,
    ],
)
def test_bad_row_invalidates_whole_page(extra):
    with pytest.raises(NetworkError):
        read_columns(_columns_page(_ROW, extra), _COURSE)


@pytest.mark.parametrize(
    "raw",
    [
        0,
        "2026-12-31",
        "2026-12-31T16:00:00",
        "2026-02-29T00:00:00Z",
        "2026-11-01T16:00:00+08:60",
        "9999-12-31T23:59:59Z",
    ],
)
def test_invalid_or_ambiguous_time(raw):
    with pytest.raises(NetworkError):
        read_columns(_columns_page(dict(_ROW, dueDate=raw)), _COURSE)


@pytest.mark.parametrize(
    "status, mime", [(302, "application/json"), (403, "application/json"), (200, "text/html")]
)
def test_bad_response_is_not_parsed(status, mime):
    page = _columns_page()
    response = page.context.request.get.return_value
    response.status = status
    response.headers = {"content-type": mime}
    with pytest.raises(NetworkError):
        read_columns(page, _COURSE)
    response.json.assert_not_called()
    response.dispose.assert_called_once_with()


@pytest.mark.parametrize("payload", [[], {}, {"results": []}, {"paging": {}, "results": []}])
def test_reject_unsupported_shape(payload):
    page = _columns_page()
    page.context.request.get.return_value.json.return_value = payload
    with pytest.raises(NetworkError):
        read_columns(page, _COURSE)


def test_parse_error_is_sanitized_and_browser_close_propagates():
    page = _columns_page()
    get = page.context.request.get
    get.return_value.json.side_effect = ValueError("private")
    with pytest.raises(NetworkError) as exc:
        read_columns(page, _COURSE)
    assert "private" not in str(exc.value)
    get.return_value.dispose.assert_called_once_with()
    get.side_effect = PWTimeout("private")
    with pytest.raises(NetworkError) as exc:
        read_columns(page, _COURSE)
    assert "private" not in str(exc.value)
    get.side_effect = TargetClosedError("closed")
    with pytest.raises(TargetClosedError):
        read_columns(page, _COURSE)


# 评分列匹配与加速条件

_TIME = datetime(2027, 3, 17, 23, 59, tzinfo=timezone(timedelta(hours=8)))
_COL = GradeColumn("_88_1", "_9_1", _TIME, "2027-03-17T15:59:00.000Z")
_GRADE = DeadlineEvidence("grades", _TIME.date(), "Due: Mar 17, 2027")
_TASK = resolve_deadline(
    DueItem("_1_1", "TST1001", "Test", "Report", None, content_id="_9_1", provider="blackboard"),
    _GRADE,
)


@pytest.mark.parametrize(
    "rows,n",
    [
        ([_COL, replace(_COL, column_id="_87_1")], 2),
        ([_COL, replace(_COL, column_id="_87_1", content_id="")], 2),
        ([replace(_COL, content_id="_10_1")], 1),
        ([_COL], 2),
        ([], 1),
    ],
)
def test_unreliable_scope_falls_back_to_old_path(rows, n):
    plan = plan_columns([_TASK], rows, n)
    assert not plan.ready and plan.status == "inconsistent" and plan.notes


@pytest.mark.parametrize("grade_dates", [1, 2])
def test_extra_dated_column_preserves_missing_entry_and_known_conflict(grade_dates):
    changed = replace(_COL, due_at=_TIME + timedelta(days=1), raw="2027-03-18T15:59:00Z")
    extra = replace(_COL, column_id="_89_1", content_id="_10_1")
    plan = plan_columns([_TASK], [changed, extra], grade_dates)
    assert plan.status == "inconsistent" and not plan.ready
    assert plan.unmatched == [extra]
    assert any(
        extra.column_id in note and extra.content_id in note and extra.raw in note
        for note in plan.notes
    )
    assert plan.conflicts[_TASK.content_id].text == changed.raw
    assert resolve_deadline(_TASK, plan.conflicts[_TASK.content_id]).date_conflict


def test_optional_or_undated_columns_do_not_signal_a_missing_entry():
    undated = GradeColumn("_89_1", "_10_1", None, "")
    plan = plan_columns([_TASK], [_COL, undated], 1)
    assert not plan.unmatched and _TASK.content_id in plan.ready
    manual = replace(_COL, column_id="_90_1", content_id="")
    plan = plan_columns([_TASK], [_COL, undated, manual], 2)
    assert not plan.unmatched and not plan.ready and plan.status == "inconsistent"


def test_fallback_does_not_pair_duplicate_ids_or_discard_other_conflicts():
    changed = replace(_COL, due_at=_TIME + timedelta(days=1), raw="2027-03-18T15:59:00Z")
    other = replace(_TASK, content_id="_10_1")
    other_col = replace(changed, content_id=other.content_id, column_id="_89_1")
    for items, rows in (
        ([_TASK, other, other], [changed, other_col]),
        ([_TASK, other], [changed, other_col, replace(other_col, column_id="_90_1")]),
    ):
        plan = plan_columns(items, rows, len(rows))
        assert not plan.ready and not plan.unmatched
        assert list(plan.conflicts) == [_TASK.content_id]


def test_conflict_with_content_survives_missing_grades_date():
    content = DeadlineEvidence("content", _TIME.date(), "Submit by 09:00", "09:00")
    item = replace(_TASK, deadline_evidence=(content,), sources=("content",))
    plan = plan_columns([item], [_COL], 0)
    assert not plan.ready and plan.status == "inconsistent"
    assert plan.conflicts[item.content_id].time == "23:59"


def test_only_one_item_needs_seconds_review():
    other = replace(_TASK, content_id="_10_1")
    explicit = DeadlineEvidence("content", _TIME.date(), "23:59:59", "23:59:59")
    uncertain = resolve_deadline(other, explicit)
    plan = plan_columns(
        [uncertain, _TASK], [_COL, replace(_COL, column_id="_89_1", content_id="_10_1")], 2
    )
    assert list(plan.ready) == ["_9_1"]
    ev = plan.ready["_9_1"]
    assert ev.text == _COL.raw and ev.source == "columns" and ev.time == "23:59"
    assert ev.display_text == "2027-03-17 23:59（北京时间）"
    assert plan.notes and "_10_1" in plan.notes[0] and _COL.raw in plan.notes[0]
    assert not plan.conflicts
    detail = DeadlineEvidence("detail", _TIME.date(), "23:59", "23:59")
    assert resolve_deadline(uncertain, detail).due_time == "23:59:59"


@pytest.mark.parametrize(
    ("second", "content_time", "conflict"),
    [
        (0, "23:59:59", False),
        (45, "23:59", False),
        (45, "23:59:45", False),
        (45, "23:59:59", True),
        (45, "23:59:00", True),
    ],
)
def test_column_seconds_are_compared_at_shared_precision(second, content_time, conflict):
    col = replace(_COL, due_at=_TIME.replace(second=second), raw=f"2027-03-17T15:59:{second:02}Z")
    content = DeadlineEvidence("content", _TIME.date(), content_time, content_time)
    item = resolve_deadline(_TASK, content)
    plan = plan_columns([item], [col], 1)
    stamp = plan.matched[item.content_id]
    assert not plan.ready and (item.content_id in plan.conflicts) is conflict
    assert stamp.time == ("23:59:45" if second else "23:59")
    assert stamp.text == col.raw and stamp.display_text == f"2027-03-17 {stamp.time}（北京时间）"


def test_no_matching_grade_or_duplicate_content_never_skipped():
    for items in (
        [_TASK, _TASK],
        [replace(_TASK, review_reasons=("核对提交方式",))],
        [replace(_TASK, deadline_evidence=())],
        [replace(_TASK, deadline_evidence=(_GRADE, _GRADE))],
    ):
        assert not plan_columns(items, [_COL], 1).ready
    for col in (
        replace(_COL, due_at=None, raw=""),
        replace(_COL, due_at=_TIME.replace(second=30), raw="2027-03-17T15:59:30Z"),
    ):
        assert not plan_columns([_TASK], [col], int(col.due_at is not None)).ready


def test_real_conflict_survives_detail_reread():
    col = replace(_COL, due_at=_TIME + timedelta(days=1), raw="2027-03-18T15:59:00.000Z")
    plan = plan_columns([_TASK], [col], 1)
    assert not plan.ready
    result = resolve_deadline(
        _TASK, plan.conflicts["_9_1"], DeadlineEvidence("detail", _TIME.date(), "23:59", "23:59")
    )
    assert result.date_conflict and result.needs_review and not result.due_time


def test_page_retry_is_bounded_and_never_retries_auth():
    page = Mock()
    reader = PageReader(page)
    task = Mock(side_effect=[TimeoutError(), "ok"])
    assert reader.read(task) == "ok" and reader.retries == 1
    task = Mock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        reader.read(task)
    assert task.call_count == 2 and reader.retries == 2
    task = Mock(side_effect=AuthError("已失效"))
    with pytest.raises(AuthError):
        reader.read(task)
    assert task.call_count == 1 and reader.retries == 2


# 成绩页与折叠详情

_GRADES = f"{BASE}{GRADEBOOK_PATH}?course_id=_1_1"
_DETAIL = (
    f"{BASE}/webapps/assignment/uploadAssignment?content_id=_2_1&course_id=_1_1&group_id=&mode=view"
)


def _deadline_page(data, *, address="", status=200):
    page = Mock()

    def goto(url, **kwargs):
        page.url = address or url
        return SimpleNamespace(status=status)

    page.goto.side_effect = goto
    page.evaluate.return_value = data
    return page


def test_grades_wait_for_stable_rows_and_retain_identical_titles():
    rows = [
        ["Total", ""],
        ["Assignment 1", "Due: Oct 30, 2026"],
        ["Assignment 1", "Due: Nov 27, 2026"],
        ["Lab", "Last Activity: Dec 25, 2026"],
        ["Essay", "Due: No Due Date"],
    ]
    page = _deadline_page(None)
    page.evaluate.side_effect = [None, rows[:2], rows, rows]
    results = read_grade_deadlines(page, _COURSE)
    assert [name for name, _ in results] == ["Assignment 1"] * 2
    assert [ev.day for _, ev in results] == [date(2026, 10, 30), date(2026, 11, 27)]
    assert all(ev.source == "grades" and ev.url == _GRADES and not ev.time for _, ev in results)
    assert page.goto.call_count == 1 and page.url == _GRADES
    script = page.evaluate.call_args.args[0]
    assert ".cell.gradable" in script and ".activityType" in script
    assert ".cell.grade " not in script and ".cell.activity" not in script


@pytest.mark.parametrize("rows", [None, [["", "Due: Oct 30, 2026"]], [["Lab", "Due:"]]])
def test_grades_not_ready_or_incomplete(rows):
    with pytest.raises(NetworkError):
        read_grade_deadlines(_deadline_page(rows), _COURSE)


def test_grades_explicit_empty_and_totals_only():
    assert read_grade_deadlines(_deadline_page([]), _COURSE) == []
    assert (
        read_grade_deadlines(_deadline_page([["Weighted Total", ""], ["Total", ""]]), _COURSE) == []
    )


_TERM_COURSE = Course("_1_1", "2026-27 Term 1 CSC5010")
_UPCOMING = {
    "status_text": "Upcoming",
    "status_alt": "",
    "published": "false",
    "row_class": "sortable_item_row upcoming_item_row",
    "has_grade": False,
    "last_activity": False,
}


@pytest.mark.parametrize("source", ["veriguide", "todo"])
def test_stale_grade_cannot_date_current_entry_or_create_conflict(source):
    course = _TERM_COURSE
    title = "Homework 1"
    if source == "veriguide":
        entry = replace(
            paper_entry(course), title=title, body_text="Please upload your essay here."
        )
        [current] = parse_content_tasks([entry], course)
        assert current.provider == "veriguide" and current.due_date is None
    else:
        [current] = scraper.parse_due_entries(
            [{"title": title, "due_text": "Due: Dec 30, 2026"}], course
        )
        assert current.due_date == date(2026, 12, 30)

    page = _deadline_page(
        [[title, "Due: Mar 1, 2026", _UPCOMING], ["Homework 2", "Due: Dec 31, 2026", _UPCOMING]]
    )
    rows = read_grade_deadlines(page, course)
    kept, other = due.merge_grade_deadlines(course, [current], rows)
    assert kept == current and not kept.date_conflict
    assert [name for name, _ in rows] == [other.title] == ["Homework 2"]
    assert other.due_date == date(2026, 12, 31) and other.needs_review


def test_stale_grade_does_not_make_current_namesake_ambiguous():
    page = _deadline_page(
        [["Essay", "Due: Mar 1, 2026", _UPCOMING], ["Essay", "Due: Sep 1, 2026", _UPCOMING]]
    )
    rows = read_grade_deadlines(page, _TERM_COURSE)
    [entry] = parse_content_tasks([native_assignment(_TERM_COURSE, title="Essay")], _TERM_COURSE)
    [bound] = due.merge_grade_deadlines(_TERM_COURSE, [entry], rows)
    assert bound.content_id == entry.content_id and bound.due_date == date(2026, 9, 1)
    assert bound.sources == ("content", "grades") and not bound.date_conflict


@pytest.mark.parametrize(
    "updated",
    [
        {"status_text": "Graded"},
        {"status_text": "Submitted", "last_activity": True},
        {"status_alt": "In Progress"},
        {"has_grade": True},
        {"published": "true"},
    ],
)
def test_prior_term_grade_with_real_activity_is_retained(updated):
    page = _deadline_page([["Essay", "Due Date: Mar 1, 2026", {**_UPCOMING, **updated}]])
    [(title, stamp)] = read_grade_deadlines(page, _TERM_COURSE)
    assert title == "Essay" and stamp.day == date(2026, 3, 1)
    # 学期判定所用的状态、公布及分数标记不进入待办输出。
    assert stamp.as_dict() == {
        "source": "grades",
        "text": "Due Date: Mar 1, 2026",
        "date": "2026-03-01",
        "time": None,
        "url": _GRADES,
    }


def test_prior_term_grade_without_term_information_is_retained():
    page = _deadline_page([["Essay", "Due: Mar 1, 2026"]])
    [(title, stamp)] = read_grade_deadlines(page, _COURSE)
    assert title == "Essay" and stamp.day == date(2026, 3, 1)


@pytest.mark.parametrize(
    ("name", "activity"),
    [
        ("Report", "Due: No Due Date"),
        ("report", ""),
        ("TST1001_Report", "Last Activity: Dec 28, 2026"),
    ],
)
def test_undated_grade_counts_for_title_matching_only(name, activity):
    page = _deadline_page([[name, activity], ["Report", "Due: Dec 27, 2026"]])
    rows = read_grade_deadlines(page, _COURSE)
    assert len(rows) == 1 and "grade_title_ambiguous" not in rows[0][1].as_dict()
    native = DueItem(_COURSE.bb_id, _COURSE.code, _COURSE.title, "Report", None, content_id="_2_1")
    untouched, separate = due.merge_grade_deadlines(_COURSE, [native], rows)
    assert untouched == native
    assert not separate.content_id and separate.sources == ("grades",)
    assert separate.due_date == DAY and "同名" in "".join(separate.review_reasons)


@pytest.mark.parametrize(
    "raw", ["TST1001期末论文", "期末论文提交入口", "TST1001期末论文：提交入口"]
)
@pytest.mark.parametrize("other", ["Due: None", "Due: Dec 28, 2026"])
def test_grade_display_alias_blocks_binding_even_if_only_one_row_has_a_date(raw, other):
    [native] = parse_content_tasks([native_assignment(_COURSE, title=raw)], _COURSE)
    assert native.title == "期末论文"
    rows = read_grade_deadlines(
        _deadline_page([["期末论文", "Due: Dec 27, 2026"], [raw, other]]), _COURSE
    )
    assert len(rows) == (1 if other == "Due: None" else 2)
    assert all(e.grade_title_ambiguous for _, e in rows)
    unchanged, *manual = due.merge_grade_deadlines(_COURSE, [native], rows)
    assert unchanged == native and unchanged.due_date is None
    assert [t.title for t in manual] == [name for name, _ in rows]
    assert all(not t.content_id and "同名" in "".join(t.review_reasons) for t in manual)


@pytest.mark.parametrize("grade", ["TST1001期末论文提交入口", "期末论文"])
def test_grade_matches_unique_native_original_or_display_title(grade):
    raw = "TST1001期末论文提交入口"
    [native] = parse_content_tasks([native_assignment(_COURSE, title=raw)], _COURSE)
    rows = read_grade_deadlines(_deadline_page([[grade, "Due: Dec 27, 2026"]]), _COURSE)
    [bound] = due.merge_grade_deadlines(_COURSE, [native], rows)
    assert bound.content_id == native.content_id and bound.title == "期末论文"
    assert bound.due_date == DAY and "grades" in bound.sources


@pytest.mark.parametrize("grade", ["TST1001期末论文", "期末论文"])
def test_grade_cannot_choose_between_prefixed_todo_and_native(grade):
    [native] = parse_content_tasks([native_assignment(_COURSE, title="期末论文")], _COURSE)
    todo = DueItem(_COURSE.bb_id, _COURSE.code, _COURSE.title, "TST1001期末论文", None)
    tasks = due.merge_due_items([todo], [], [native])
    rows = read_grade_deadlines(_deadline_page([[grade, "Due: Dec 27, 2026"]]), _COURSE)
    first, second, candidate = due.merge_grade_deadlines(_COURSE, tasks, rows)
    assert [first, second] == tasks
    assert (
        candidate.sources == ("grades",) and candidate.due_date == DAY and not candidate.content_id
    )


def test_grade_display_alias_without_exact_native_name_cannot_supply_a_date():
    [native] = parse_content_tasks([native_assignment(_COURSE, title="期末论文")], _COURSE)
    rows = read_grade_deadlines(
        _deadline_page([["期末论文提交入口", "Due: Dec 27, 2026"]]), _COURSE
    )
    unchanged, manual = due.merge_grade_deadlines(_COURSE, [native], rows)
    assert unchanged == native and not unchanged.due_date
    assert manual.title == "期末论文提交入口" and manual.due_date == DAY and not manual.content_id


def test_grade_alias_rechecked_even_when_rows_have_no_duplicate_flag(tmp_path):
    todo = DueItem(_COURSE.bb_id, _COURSE.code, _COURSE.title, "期末论文", DAY, sources=("todo",))
    stamp = DeadlineEvidence("grades", DAY, "Due: Dec 27, 2026")
    rows = [("期末论文", stamp)]
    items = due.merge_grade_deadlines(_COURSE, [todo], rows)
    path = tmp_path / "due.md"
    assert due.write_due_markdown(path, [_COURSE], items, today=DAY)
    old = due.pending_todos(path)[_COURSE.bb_id]
    assert not old.recheck_grades(_COURSE, rows)
    rows.append(("TST1001期末论文提交入口", stamp))
    first, second, third = due.merge_grade_deadlines(_COURSE, [todo], rows)
    assert first == todo and second.sources == third.sources == ("grades",)
    assert old.recheck_grades(_COURSE, rows)


@pytest.mark.parametrize("namesake", ["TST1001_Assignment 1", "TST1001_Assignment 1提交入口"])
def test_grade_redraw_cannot_replace_undated_namesake_with_another_row(namesake):
    page = _deadline_page(None)
    record = ["HW 1", "Due: Dec 27, 2026"]
    first = [record, [namesake, "Due: None"]]
    page.evaluate.side_effect = chain([first], repeat([record, ["Essay", ""]]))
    reader = PageReader(page)
    with pytest.raises(TransientReadError):
        reader.read(read_grade_deadlines, _COURSE)
    assert reader.retries == 1


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("case", ["manual", "same_name", "unique"])
def test_grade_title_must_be_unique_before_skipping_detail(
    command, case, cli, courses, native_deadlines, monkeypatch, tmp_path
):
    api, detail = native_deadlines
    [column] = api.return_value
    if case == "manual":
        detail.return_value = None
        # 原生作业无日期，另一个手工评分项有截止日期。
        api.return_value = [
            replace(column, due_at=None, raw=""),
            replace(column, column_id="_99_1", content_id=""),
        ]
    name = "HW 2" if case == "unique" else "CSC5010_HW 1"
    page = _deadline_page([["Assignment 1", "Due: Dec 27, 2026"], [name, "Due: None"]])
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: read_grade_deadlines(page, c) if c == courses[0] else [],
    )
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and coverage["grade_dates"] == 1
    items = data["items" if command == "due" else "due_items"]
    if case != "unique":
        assert detail.call_count == 1 and coverage["columns_used"] == 0
        assert len(items) == 2
        native = next(i for i in items if i["content_id"])
        separate = next(i for i in items if not i["content_id"])
        assert "grades" not in native["sources"]
        assert native["due_date"] == (None if case == "manual" else "2026-12-27")
        assert separate["due_date"] == "2026-12-27" and separate["needs_review"]
    else:
        assert detail.call_count == 0 and coverage["columns_used"] == 1
        [item] = items
        assert item["due_time"] == "23:59" and not item["needs_review"]


def _seed_grade_and_todo(path, courses, title, rows, checked=""):
    """用真实清单格式保留同一课程的 To Do 和独立评分行。"""
    course = courses[0]
    todo = scraper.parse_due_entries([{"title": title, "due_text": "Due: Dec 27, 2026"}], course)
    grades = read_grade_deadlines(_deadline_page(rows), course)
    tasks = due.merge_grade_deadlines(course, todo, grades)
    assert len(tasks) == 2 and tasks[1].sources == ("grades",)
    assert due.write_due_markdown(path, courses, tasks)
    if checked:
        text = path.read_text(encoding="utf-8")
        [line] = [s for s in text.splitlines() if s.startswith("- [ ] **") and checked in s]
        path.write_text(text.replace(line, line.replace("[ ]", "[x]", 1)), encoding="utf-8")


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("native_name", ["Final Paper", "CSC5010期末论文-提交入口", ""])
def test_manual_grade_cannot_supply_native_date_or_check(
    command, native_name, cli, courses, native_deadlines, fixed_scan_day, monkeypatch, tmp_path
):
    """手工评分项与 Content 原名完全相同，原生评分行另有名称或未在成绩页显示。"""
    course = courses[0]
    entry = native_assignment(course, title=f"{course.code}期末论文提交入口")
    rows = [[entry.title, "Due: Dec 27, 2026"]]
    path = tmp_path / "due.md"
    _seed_grade_and_todo(path, courses, "期末论文", rows, " — 期末论文")

    if native_name:
        rows.append([native_name, "Due: No Due Date"])
    monkeypatch.setattr(
        deadlines,
        "read_grade_deadlines",
        lambda p, c: read_grade_deadlines(_deadline_page(rows), c) if c == course else [],
    )
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(entries=[entry] if c == course else [], pages=1),
    )
    api, detail = native_deadlines
    page = _columns_page(
        {
            "courseId": course.bb_id,
            "id": "_50_1",
            "contentId": entry.content_id,
            "name": native_name or "Final Paper",
            "dueDate": None,
        },
        {
            "courseId": course.bb_id,
            "id": "_99_1",
            "name": entry.title,
            "dueDate": "2026-12-27T15:59:00.000Z",
        },
    )
    api.return_value = read_columns(page, course)
    detail.return_value = read_detail_deadline(_deadline_page([]), course, entry.content_id)
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and coverage["columns_status"] == "inconsistent"
    assert detail.call_count == 1 and coverage["detail_dates"] == 0
    items = data["items" if command == "due" else "due_items"]
    [native] = [i for i in items if i["content_id"] == entry.content_id]
    assert native["due_date"] is None and native["sources"] == ["content"]
    [manual] = [i for i in items if i["sources"] == ["grades"]]
    assert manual["due_date"] == "2026-12-27" and manual["needs_review"]
    [line] = [s for s in path.read_text(encoding="utf-8").splitlines() if entry.content_id in s]
    assert line.startswith("- [ ] ")


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("case", ["missing", "restored", "present", "checked"])
def test_independent_grade_survives_todo_migration(
    command, case, cli, courses, native_deadlines, fixed_scan_day, monkeypatch, tmp_path
):
    """27 日的 To Do 迁移到原生入口时，不能顺带抹掉 28 日的独立成绩行。"""
    course = courses[0]
    path = tmp_path / "due.md"
    title = "Assignment 1"
    manual = [title, "Due: Dec 28, 2026"]
    checked = "2026-12-28" if case == "checked" else ""
    _seed_grade_and_todo(path, courses, title, [manual, [title, "Due: None"]], checked)
    before = file_snapshot(path)
    api, _ = native_deadlines
    [column] = api.return_value
    api.return_value.append(
        replace(
            column,
            column_id="_99_1",
            content_id="",
            due_at=column.due_at.replace(day=28),
            raw="2026-12-28T15:59:00.000Z",
        )
    )
    native = [title, "Due: Dec 27, 2026"]
    full = [native, manual]
    page = _deadline_page(full if case == "present" else [native])

    def grades(p, c):
        if c != course:
            return []
        if case == "restored" and page.goto.called:
            page.evaluate.return_value = full
        return read_grade_deadlines(page, c)

    monkeypatch.setattr(deadlines, "read_grade_deadlines", grades)
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert page.goto.call_count == (2 if case in {"missing", "restored"} else 1)
    if case == "missing":
        assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
        assert not data["due_coverage"][0]["grades_ok"] and file_snapshot(path) == before
    else:
        assert data["due_complete"] and data["due_file_status"] == "written"
        text = path.read_text(encoding="utf-8")
        assert column.content_id in text and "**2026-12-27**" in text
        assert ("**2026-12-28**" in text) == (case != "checked")
        assert "- [x] **" not in text


def test_grades_late_batch_after_network_timeout():
    initial = [["Report", "Due: Dec 27, 2026"]]
    rows = initial + [["Essay", "Due: Dec 28, 2026"]]
    page = _deadline_page(None)
    page.wait_for_load_state.side_effect = PWTimeout("网络仍未空闲")
    page.evaluate.side_effect = [initial, initial, rows, rows, rows]
    assert [name for name, _ in read_grade_deadlines(page, _COURSE)] == ["Report", "Essay"]
    assert page.goto.call_count == 1


def test_grades_wait_until_due_value_is_present():
    incomplete = [["Report", "Due:"]]
    rows = [["Report", "Due: Dec 27, 2026"]]
    page = _deadline_page(None)
    page.evaluate.side_effect = [incomplete, incomplete, rows, rows]
    [(_, result)] = read_grade_deadlines(page, _COURSE)
    assert result.day == date(2026, 12, 27)
    assert page.goto.call_count == 1


def test_detail_waits_for_late_due_column_and_value():
    page = _deadline_page(None)
    page.wait_for_load_state.side_effect = PWTimeout("网络仍未空闲")
    values = ["December 27, 2026 11:59 PM"]
    page.evaluate.side_effect = [[], [], [""], values, values, values]
    result = read_detail_deadline(page, _COURSE, "_2_1")
    assert result and result.day == date(2026, 12, 27) and result.time == "23:59"
    assert page.goto.call_count == 1
    assert page.unroute.call_args == page.route.call_args


@pytest.mark.parametrize("detail", [False, True])
def test_timeout_still_allows_confirmed_empty_view(detail):
    page = _deadline_page([])
    page.wait_for_load_state.side_effect = PWTimeout("网络仍未空闲")
    if detail:
        assert read_detail_deadline(page, _COURSE, "_2_1") is None
    else:
        assert read_grade_deadlines(page, _COURSE) == []
    assert page.evaluate.call_count == 3


@pytest.mark.parametrize("detail", [False, True])
def test_retry_discards_partial_frame_and_reinstalls_detail_guard(detail):
    page = _deadline_page(None)
    reader = PageReader(page)

    def snapshot(script):
        if page.goto.call_count == 1:
            return [""] if detail else [["Report", "Due:"]]
        return ["Dec 27, 2026"] if detail else [["Essay", "Due: Dec 28, 2026"]]

    page.evaluate.side_effect = snapshot
    if detail:
        result = reader.read(read_detail_deadline, _COURSE, "_2_1")
        assert result and result.day == date(2026, 12, 27)
        assert (
            page.route.call_count == 2 and page.unroute.call_args_list == page.route.call_args_list
        )
    else:
        assert [name for name, _ in reader.read(read_grade_deadlines, _COURSE)] == ["Essay"]
    assert reader.retries == 1 and page.goto.call_count == 2


@pytest.mark.parametrize("detail", [False, True])
def test_redraw_must_not_erase_seen_due_column(detail):
    page = _deadline_page(None)
    reader = PageReader(page)

    def snapshot(script):
        if page.goto.call_count == 1:
            if page.evaluate.call_count == 1:
                return ["Dec 27, 2026"] if detail else [["Essay", "Due: Dec 27, 2026"]]
            # 成绩行仍在，也可能仅仅丢失了行内的 Due 文本。
            return [] if detail else [["Essay", ""]]
        return ["Dec 28, 2026"] if detail else [["Essay", "Due: Dec 28, 2026"]]

    page.evaluate.side_effect = snapshot
    if detail:
        result = reader.read(read_detail_deadline, _COURSE, "_2_1")
    else:
        [(_, result)] = reader.read(read_grade_deadlines, _COURSE)
    assert result and result.day == date(2026, 12, 28)
    assert reader.retries == 1


@pytest.mark.parametrize("detail", [False, True])
def test_rejects_late_cross_course_redirect_without_retry(detail):
    page = _deadline_page(None)
    reader = PageReader(page)

    def snapshot(script):
        page.url = page.url.replace("course_id=_1_1", "course_id=_3_1")
        return []

    page.evaluate.side_effect = snapshot
    with pytest.raises(NetworkError, match="跳转"):
        if detail:
            reader.read(read_detail_deadline, _COURSE, "_2_1")
        else:
            reader.read(read_grade_deadlines, _COURSE)
    assert reader.retries == 0
    assert page.unroute.call_args_list == page.route.call_args_list


@pytest.mark.parametrize(
    ("raw", "day", "clock"),
    [
        ("October 30, 2026 11:59 PM", date(2026, 10, 30), "23:59"),
        ("December 27, 2026 12:01:02 AM", date(2026, 12, 27), "00:01:02"),
        ("2026年12月10日 12:00", date(2026, 12, 10), "12:00"),
        ("12/11/26", date(2026, 12, 11), ""),
        ("2026-12-12", date(2026, 12, 12), ""),
        ("February 29, 2026", None, ""),
        ("To be announced", None, ""),
    ],
)
def test_detail_uses_collapsed_value_without_entering_new_attempt(raw, day, clock):
    page = _deadline_page([raw])
    result = read_detail_deadline(page, _COURSE, "_2_1")
    assert result is not None
    assert result.source == "detail" and result.url == _DETAIL
    assert result.text == raw and result.day == day and result.time == clock
    assert page.goto.call_count == 1 and page.url == _DETAIL
    assert not page.click.called and not page.set_input_files.called
    script = page.evaluate.call_args.args[0]
    assert "#assignmentInfo" in script and "nextElementSibling.textContent" in script
    assert "innerText" not in script and "click(" not in script


@pytest.mark.parametrize("values", [[], ["No Due Date"], ["N/A"]])
def test_detail_explicit_no_deadline(values):
    assert read_detail_deadline(_deadline_page(values), _COURSE, "_2_1") is None


@pytest.mark.parametrize("values", [None, [""], ["Dec 7, 2026", "Dec 27, 2026"]])
def test_detail_unreadable_or_conflicting_values(values):
    with pytest.raises(TransientReadError):
        read_detail_deadline(_deadline_page(values), _COURSE, "_2_1")


@pytest.mark.parametrize(
    "url",
    [
        _DETAIL.replace("_2_1", "_4_1"),
        _DETAIL.replace("_1_1", "_4_1"),
        _DETAIL.replace("mode=view", "mode=edit"),
        _DETAIL.replace(BASE, "https://example.org"),
    ],
)
def test_detail_wrong_assignment_rejected_before_reading(url):
    page = _deadline_page([], address=url)
    with pytest.raises(NetworkError):
        read_detail_deadline(page, _COURSE, "_2_1")
    assert not page.evaluate.called


def test_invalid_ids_login_redirect_and_http_error():
    page = _deadline_page(None)
    with pytest.raises(UsageError):
        read_detail_deadline(page, _COURSE, "_2_1&mode=edit")
    with pytest.raises(UsageError):
        read_grade_deadlines(page, Course("wrong", "TST1001"))
    assert not page.goto.called
    with pytest.raises(AuthError):
        read_grade_deadlines(_deadline_page([], address=f"{BASE}/webapps/login/"), _COURSE)
    with pytest.raises(NetworkError):
        read_detail_deadline(_deadline_page([], status=403), _COURSE, "_2_1")


@pytest.mark.parametrize(
    ("short", "long", "expected"),
    [
        ("Dec 31, 2026", "December 31, 2026", date(2026, 12, 31)),
        ("Jan 1, 2027", "January 1, 2027", date(2027, 1, 1)),
        ("Jan 1, 2026", "January 1, 2026", date(2026, 1, 1)),
        ("Oct 30, 2026", "October 30, 2026", date(2026, 10, 30)),
        ("Jan 1", "January 1", None),
    ],
)
def test_explicit_year_survives_term_boundary(short, long, expected):
    """明确给出的年份不能被当前学期改写，缺年份时也不擅自推断。"""
    [(_, grades)] = read_grade_deadlines(_deadline_page([["Lab", f"Due: {short}"]]), _COURSE)
    detail = read_detail_deadline(_deadline_page([f"{long} 11:59 PM"]), _COURSE, "_2_1")
    assert detail is not None and detail.day == grades.day == expected
    assert not grades.time and detail.time == "23:59"


def test_grade_redirect_accepts_only_course_specific_blackboard_stream():
    url = (
        BASE
        + "/webapps/bb-mygrades-BBLEARN/myGrades?course_id=_1_1&stream_name=mygrades&is_stream=false"
    )
    page = _deadline_page([["Project", "Due: Nov 27, 2026"]], address=url)
    [(_, date_row)] = read_grade_deadlines(page, _COURSE)
    assert date_row.day == date(2026, 11, 27)
    for other in (
        url.replace("_1_1", "_6_1"),
        url.replace("mygrades&", "notifications&"),
        url.replace(BASE, "https://example.org"),
    ):
        with pytest.raises(NetworkError):
            read_grade_deadlines(_deadline_page([], address=other), _COURSE)


# 重试后保留已见期限和冲突

_ORIGINAL = "April 1, 2098 5:00 PM"


def _snapshot_for(source, value):
    if not value:
        return []
    if source == "detail":
        return [value]
    return [["Report", f"Due: {value}"]]


def _read_retried_deadline(reader, source):
    if source == "detail":
        return reader.read(read_detail_deadline, _COURSE, "_2_1")
    results = reader.read(read_grade_deadlines, _COURSE)
    return results[0][1] if results else None


@pytest.mark.parametrize("source", ["grades", "detail"])
@pytest.mark.parametrize("lost", ["", "None", "N/A", "无截止日期", "April 1, 2098", "TBD 17:00"])
def test_retry_cannot_accept_reduced_deadline(source, lost):
    page = _deadline_page(None)
    reader = PageReader(page)
    page.evaluate.side_effect = chain(
        [_snapshot_for(source, _ORIGINAL)], repeat(_snapshot_for(source, lost))
    )
    with pytest.raises(TransientReadError):
        _read_retried_deadline(reader, source)
    assert reader.retries == 1
    assert page.route.call_args_list == page.unroute.call_args_list


@pytest.mark.parametrize("source", ["grades", "detail"])
@pytest.mark.parametrize("on_retry", [False, True])
def test_recovery_uses_stable_new_date_without_merging_old_page(source, on_retry):
    page = _deadline_page(None)
    reader = PageReader(page)

    def read(script):
        if page.evaluate.call_count == 1:
            return _snapshot_for(source, _ORIGINAL)
        if page.goto.call_count == 1 and (on_retry or page.evaluate.call_count == 2):
            return _snapshot_for(source, "None")
        return _snapshot_for(source, "April 2, 2098 8:00 PM")

    page.evaluate.side_effect = read
    result = _read_retried_deadline(reader, source)
    assert result and result.day == date(2098, 4, 2) and result.time == "20:00"
    assert reader.retries == int(on_retry)
    # 同一个读取器执行下一次独立读取，允许确实没有截止栏或明确撤销。
    page.evaluate.side_effect = None
    page.evaluate.return_value = _snapshot_for(source, "No Due Date")
    assert _read_retried_deadline(reader, source) is None


@pytest.mark.parametrize(
    "after",
    [
        [["Lab", "Due: None"], ["Lab", "Due: April 2, 2098"]],
        [["Lab", "Due: April 1, 2098"], ["Lab", "Due: April 2, 2098"]],
        [["Lab", "Due: April 1, 2098"], ["Lab", "Due: April 2, 2098 20:00"]],
        [["Lab", "Due: April 2, 2098"], ["Other", "Due: April 1, 2098 17:00"]],
    ],
)
def test_one_grade_row_cannot_cover_another(after):
    rows = [["Lab", f"Due: {_ORIGINAL}"], ["Lab", "Due: April 2, 2098"]]
    page = _deadline_page(None)
    page.evaluate.side_effect = chain([rows], repeat(after))
    with pytest.raises(TransientReadError):
        PageReader(page).read(read_grade_deadlines, _COURSE)


def test_grade_rows_may_reorder_or_gain_clock():
    rows = [["Lab", f"Due: {_ORIGINAL}"], ["Lab", "Due: April 2, 2098"]]
    final = [["Lab", "Due: April 2, 2098 20:00"], rows[0]]
    page = _deadline_page(None)
    page.evaluate.side_effect = [rows, final, final]
    assert [e.time for _, e in PageReader(page).read(read_grade_deadlines, _COURSE)] == [
        "20:00",
        "17:00",
    ]


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("source", ["grades", "detail"])
@pytest.mark.parametrize("lost", ["", "None", "April 1, 2098"])
def test_incomplete_retry_protects_previous_reminder(
    cli, monkeypatch, courses, tmp_path, command, source, lost
):
    page = _deadline_page(None)
    monkeypatch.setattr(service.launcher, "open_page", lambda *a, **kw: nullcontext(page))
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", read_grade_deadlines)
    if source == "detail":
        monkeypatch.setattr(
            service.content,
            "scan_content_tree",
            lambda p, c, **kw: ContentScan(
                entries=[native_assignment(c)] if c == courses[0] else [], pages=1
            ),
        )

    def run(*frames):
        observed = chain(frames, repeat(frames[-1]))

        def read(script):
            if f"course_id={courses[1].bb_id}" in page.url:
                return []
            if source == "detail" and "uploadAssignment" not in page.url:
                return [["Assignment 1", "Due: April 3, 2098"]]
            return _snapshot_for(source, next(observed))

        page.evaluate.side_effect = read
        result = cli(["--json", command, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        return result.json()

    first = run(_ORIGINAL)
    assert first["due_complete"] and first["date_conflicts"] == int(source == "detail")
    [task] = first["items" if command == "due" else "due_items"]
    assert task["due_date"] == "2098-04-01"
    path = tmp_path / "due.md"
    before = file_snapshot(path)
    assert b"17:00" in before[0]

    data = run(_ORIGINAL, lost)
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert data[source + "_failed"] == 1
    check, other = data["due_coverage"]
    assert not check[source + "_ok"] and check["page_retries"] == 1
    assert other["grades_ok"] and not other["page_retries"]
    assert file_snapshot(path) == before
    assert page.route.call_args_list == page.unroute.call_args_list

    recovered = run(_ORIGINAL)
    assert recovered["due_complete"] and recovered["due_file_status"] == "unchanged"
    assert file_snapshot(path) == before


@pytest.mark.parametrize("source", ["grades", "detail"])
def test_seconds_lost_on_redraw(source):
    page = _deadline_page(None)
    page.evaluate.side_effect = chain(
        [_snapshot_for(source, "April 1, 2098 17:00:59")],
        repeat(_snapshot_for(source, "April 1, 2098 17:00")),
    )
    with pytest.raises(TransientReadError):
        _read_retried_deadline(PageReader(page), source)


@pytest.mark.parametrize("source", ["grades", "detail"])
@pytest.mark.parametrize("restore", [False, True])
def test_loading_frame_carries_evidence_but_cannot_be_final(source, restore):
    page = _deadline_page(None)
    data = _snapshot_for(source, _ORIGINAL)

    def read(script):
        if page.evaluate.call_count <= 2:
            return {"partial": data} if "partial" in script else None
        return data if restore else []

    page.evaluate.side_effect = read
    if restore:
        result = _read_retried_deadline(PageReader(page), source)
        assert result and result.time == "17:00"
        assert page.evaluate.call_count == 4
    else:
        with pytest.raises(TransientReadError):
            _read_retried_deadline(PageReader(page), source)


def test_incomplete_grade_row_does_not_hide_another_valid_deadline():
    page = _deadline_page(None)
    page.evaluate.side_effect = chain(
        [[["Lab", "Due:"], ["Essay", f"Due: {_ORIGINAL}"]]],
        repeat([["Lab", "Due: April 1, 2098"], ["Essay", "Due: None"]]),
    )
    with pytest.raises(TransientReadError):
        PageReader(page).read(read_grade_deadlines, _COURSE)


# 分批加载的命令行保护


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("source", ["grades", "detail"])
def test_late_batch_then_incomplete_refresh(cli, monkeypatch, courses, previous, command, source):
    page = Mock()
    page.wait_for_load_state.side_effect = PWTimeout("网络仍未空闲")
    incomplete = False
    frame = 0

    def goto(url, **kwargs):
        nonlocal frame
        frame = 0
        page.url = url

    def snapshot(script):
        nonlocal frame
        frame += 1
        if f"course_id={courses[1].bb_id}" in page.url:
            return []
        detail = "uploadAssignment" in page.url
        if frame <= 2:
            return [] if detail else [["Report", "Due: Dec 27, 2026"]]
        if incomplete and detail == (source == "detail"):
            return None
        if detail:
            return ["December 29, 2026 11:59 PM"]
        return [["Report", "Due: Dec 27, 2026"], ["Essay", "Due: Dec 28, 2026"]]

    page.goto.side_effect = goto
    page.evaluate.side_effect = snapshot
    monkeypatch.setattr(service.launcher, "open_page", lambda *a, **kw: nullcontext(page))
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", read_grade_deadlines)
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(
            entries=[native_assignment(c)] if c == courses[0] else [], pages=1
        ),
    )

    args = ["--json", command, "--root", str(previous.parent)]
    key = "items" if command == "due" else "due_items"
    first = cli(args)
    assert first.exit_code == 0, first.stderr
    data = first.json()
    assert data["due_complete"] and data["due_file_status"] == "written"
    records = {row["title"]: row for row in data[key]}
    assert records["Essay"]["due_date"] == "2026-12-28"
    assert records["Assignment 1"]["due_time"] == "23:59"
    assert "Essay" in previous.read_text(encoding="utf-8")

    before = file_snapshot(previous)
    incomplete = True
    second = cli(args)
    assert second.exit_code == 0, second.stderr
    data = second.json()
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert data[source + "_failed"] == 1 and data["due_coverage"][0]["page_retries"] == 1
    assert any(row["title"] == "Assignment 1" for row in data[key])
    assert file_snapshot(previous) == before


# 系统截止时间与原文依据


DAY = date(2026, 12, 27)


@pytest.mark.parametrize(
    "text",
    [
        "Due: 2026-12-27 17:00",
        "Due: 2026/12/27 17:00",
        "截止：2026年12月27日 17:00",
        "Due: 27 December 2026 at 17:00",
        "Due: Dec 27, 2026 5:00 PM",
    ],
)
def test_todo_explicit_dates_survive_conflicting_content(text):
    todos = scraper.parse_due_entries([{"title": "Report", "due_text": text}], _COURSE)
    content = DueItem(
        _COURSE.bb_id,
        _COURSE.code,
        _COURSE.title,
        "Report",
        date(2026, 12, 29),
        content_id="_11_1",
        sources=("content",),
        due_time="19:00",
    )
    [item] = due.merge_due_items(todos, [], [content])
    assert item.date_conflict and item.needs_review and not item.due_time
    assert [(e.source, e.day, e.time) for e in item.deadline_evidence] == [
        ("todo", DAY, "17:00"),
        ("content", content.due_date, "19:00"),
    ]
    assert text in due.build_due_markdown([_COURSE], [item])


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize(
    "raw", ["Due: 31/14/26", "Due: Dec 27", "Due: 2026-12-27 / 2026-12-28", "Due: TBD"]
)
def test_unparsed_todo_blocks_fast_path_but_keeps_other_sources(
    cli, command, courses, native_deadlines, previous, monkeypatch, raw
):
    _, detail = native_deadlines
    monkeypatch.setattr(
        scraper,
        "scrape_due_items",
        lambda p, c, console: (
            scraper.parse_due_entries([{"title": "Assignment 1", "due_text": raw}], c)
            if c == courses[0]
            else []
        ),
    )
    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [item] = data["items" if command == "due" else "due_items"]
    assert detail.call_count == 1 and data["due_coverage"][0]["columns_used"] == 0
    assert item["needs_review"] and item["due_date"] == DAY.isoformat()
    assert any(
        r["source"] == "todo" and not r["date"] and r["text"] == raw
        for r in item["deadline_evidence"]
    )
    assert raw in result.stderr and raw in previous.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["due", "run"])
def test_fallback_keeps_independent_grade_and_column_clock(
    cli, command, previous, native_deadlines
):
    api, detail = native_deadlines
    [stamp] = api.return_value
    api.return_value.append(replace(stamp, content_id="", column_id="_99_1"))
    detail.return_value = DeadlineEvidence("detail", DAY, "Dec 27, 2026")
    result = cli(["--json", command, "--root", str(previous.parent)])
    data = result.json()
    [item] = data["items" if command == "due" else "due_items"]
    assert data["due_complete"] and detail.call_count == 1
    assert data["due_coverage"][0]["columns_status"] == "inconsistent"
    assert data["due_coverage"][0]["columns_used"] == 0
    assert item["due_time"] == "23:59" and not item["needs_review"]
    assert {"grades", "detail", "columns"} <= set(item["sources"])
    assert sum(r["text"] == stamp.raw for r in item["deadline_evidence"]) == 1
    assert "23:59" in previous.read_text(encoding="utf-8")


def test_shrinking_grade_clocks_cannot_silently_skip_detail(
    cli, courses, native_deadlines, tmp_path, monkeypatch
):
    """首帧 10 时或 11 时，后续只剩与评分列相同的 10 时。核对最终清单。"""
    courses[:] = courses[:1]
    columns, detail = native_deadlines
    local = datetime(2026, 12, 21, 10, tzinfo=timezone(timedelta(hours=8)))
    columns.return_value = [GradeColumn("_50_1", "_10_1", local, "2026-12-21T02:00:00.000Z")]
    detail.return_value = DeadlineEvidence("detail", local.date(), "12/21/26 10:00 AM", "10:00")
    page = _deadline_page(None)
    many = [["Assignment 1", "Due: 12/21/26 10:00 AM or 11:00 AM"]]
    single = [["Assignment 1", "Due: 12/21/26 10:00 AM"]]
    page.evaluate.side_effect = chain([many], repeat(single))
    monkeypatch.setattr(service.launcher, "open_page", lambda *a, **kw: nullcontext(page))
    monkeypatch.setattr(deadlines, "read_grade_deadlines", read_grade_deadlines)
    result = cli(["--json", "due", "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [coverage] = data["due_coverage"]
    [item] = data["items"]
    assert item["title"] == "Assignment 1"
    assert not data["due_complete"] and data["grades_failed"] == 1
    assert not coverage["grades_ok"] and coverage["columns_used"] == 0
    assert detail.call_count == 1 and data["due_file_status"] == "skipped_incomplete"
    assert not (tmp_path / "due.md").exists()


def test_unconfirmed_column_needs_review(cli, courses, native_deadlines, previous, monkeypatch):
    _, detail = native_deadlines
    detail.return_value = None
    monkeypatch.setattr(deadlines, "read_grade_deadlines", lambda *a: [])
    data = cli(["--json", "due", "--root", str(previous.parent)]).json()
    [item] = data["items"]
    assert detail.call_count == 1 and "columns" in item["sources"]
    assert item["needs_review"] and "评分列" in "".join(item["review_reasons"])


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("clocks", ["08:00 / 23:59", "25:70", "8pm"])
def test_uncertain_grade_clock_never_skips_detail(
    cli, command, previous, courses, native_deadlines, monkeypatch, clocks
):
    _, detail = native_deadlines
    raw = "Due: 12/27/26 " + clocks
    grade = deadlines._evidence("grades", raw, "")
    monkeypatch.setattr(
        deadlines,
        "read_grade_deadlines",
        lambda p, c: [("Assignment 1", grade)] if c == courses[0] else [],
    )
    data = cli(["--json", command, "--root", str(previous.parent)]).json()
    [item] = data["items" if command == "due" else "due_items"]
    assert detail.call_count == 1 and data["due_coverage"][0]["columns_used"] == 0
    assert item["needs_review"] and raw in previous.read_text(encoding="utf-8")
    if "/" in clocks:
        assert item["date_conflict"] and item["due_time"] is None
        assert {e["time"] for e in item["deadline_evidence"] if e["source"] == "grades"} == {
            "08:00",
            "23:59",
        }
    else:
        assert any("时刻" in reason for reason in item["review_reasons"])


@pytest.mark.parametrize("source", ["grades", "detail"])
def test_ambiguous_clock_preserves_both_candidates_even_after_repeated_resolve(source):
    item = DueItem(_COURSE.bb_id, _COURSE.code, _COURSE.title, "Essay", None)
    stamp = deadlines._evidence(source, "Due 01/02/27 08:00 / 21:00", "")
    item = resolve_deadline(item, stamp)
    assert item.needs_review and item.date_conflict and not item.due_time
    assert [e.time for e in item.deadline_evidence] == ["08:00", "21:00"]
    assert resolve_deadline(item) == item


def test_matching_detail_clears_column_only_warning():
    item = DueItem(_COURSE.bb_id, _COURSE.code, _COURSE.title, "Essay", None)
    column = DeadlineEvidence("columns", DAY, "2026-12-27 22:00", "22:00")
    detail = DeadlineEvidence("detail", DAY, "12/27/26")
    preview = resolve_deadline(item, column)
    assert preview.needs_review
    final = resolve_deadline(preview, detail)
    assert not final.needs_review and final.due_time == "22:00"
    assert final == resolve_deadline(item, column, detail)


@pytest.mark.parametrize("source", ["todo", "grades", "detail"])
@pytest.mark.parametrize("invalid", ["25:00", "9 pm", "17:75:00", "17:50:77", "8点"])
def test_mixed_clock_formats_warn_even_when_one_clock_parses(source, invalid):
    raw = f"Due 12/27/26 08:00 / {invalid}"
    stamp = deadlines._evidence(source, raw, "")
    item = resolve_deadline(
        DueItem(_COURSE.bb_id, _COURSE.code, _COURSE.title, "Report", None), stamp
    )
    assert item.needs_review and not item.due_time
    assert item.deadline_evidence[0].text == raw
    assert any("时刻" in s for s in item.review_reasons)
    assert resolve_deadline(item) == item


@pytest.mark.parametrize("invalid", ["25:00", "08:00 / 25:00"])
@pytest.mark.parametrize("reverse", [False, True])
def test_invalid_duplicate_cannot_be_lost_in_todo(invalid, reverse):
    bad = f"Due 12/27/26 {invalid}"
    rows = [{"title": "Report", "due_text": t} for t in ["Due 12/27/26 08:00", bad]]
    [task] = scraper.parse_due_entries(rows[::-1] if reverse else rows, _COURSE)
    assert task.needs_review and not task.due_time
    assert bad in due.build_due_markdown([_COURSE], [task])


@pytest.mark.parametrize("text", ["8:00 am (UTC+08:00)", "08:00:59 GMT -05:00", "上午8：00"])
def test_known_clocks_do_not_require_review(text):
    [task] = scraper.parse_due_entries(
        [{"title": "Report", "due_text": f"Due 12/27/26 {text}"}], _COURSE
    )
    assert not task.needs_review and task.due_time.startswith("08:00")


# 五种来源和局部读取失败


@pytest.mark.parametrize("command", ["due", "run"])
def test_five_sources_preserve_each_deadline(command, cli, courses, monkeypatch, tmp_path):
    from bb_sync.blackboard.models import DeadlineEvidence

    day = date(2026, 12, 27)

    def content(page, course, **kw):
        return ContentScan(
            entries=[native_assignment(course)] if course == courses[0] else [paper_entry(course)],
            pages=1,
        )

    monkeypatch.setattr(service.content, "scan_content_tree", content)
    monkeypatch.setattr(
        service.scraper,
        "scrape_due_items",
        lambda p, c, con: (
            [DueItem(c.bb_id, c.code, c.title, "Assignment 1", day, sources=("todo",))]
            if c == courses[0]
            else []
        ),
    )
    monkeypatch.setattr(
        service.scraper,
        "scrape_announcement_entries",
        lambda p: [
            {
                "posted_to": courses[0].code,
                "title": "Homework 1 Released",
                "body_markdown": "Submit Homework 1 by December 27, 2026, at 18:00.",
            }
        ],
    )
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        lambda p, c: (
            [("Assignment 1", DeadlineEvidence("grades", day, "Due: Dec 27, 2026"))]
            if c == courses[0]
            else []
        ),
    )
    seen = []

    def detail(page, course, content_id):
        seen.append((course.bb_id, content_id))
        return DeadlineEvidence("detail", day, "December 27, 2026 11:59 PM", "23:59")

    monkeypatch.setattr(service.deadlines, "read_detail_deadline", detail)
    result = cli(["--json", command, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    payload = result.json()
    assert payload["due_complete"] and payload["date_conflicts"] == 1
    assert seen == [(courses[0].bb_id, "_10_1")]
    records = payload["items" if command == "due" else "due_items"]
    assert len(records) == 2
    [item] = [i for i in records if i["provider"] == "blackboard"]
    assert set(item["sources"]) == {"todo", "announcement", "content", "grades", "detail"}
    assert {d["source"] for d in item["deadline_evidence"]} == {
        "todo",
        "announcement",
        "grades",
        "detail",
    }
    assert item["date_conflict"] and item["needs_review"] and item["due_time"] is None
    assert "截止时间冲突" in result.stderr and "23:59" in result.stderr and "18:00" in result.stderr
    text = (tmp_path / "due.md").read_text(encoding="utf-8")
    assert "截止时间冲突" in text and "Due: Dec 27" in text and "11:59 PM" in text
    assert "Content 正文未找到" not in text


@pytest.mark.parametrize("command", ["run", "due"])
@pytest.mark.parametrize("source", ["grades", "detail"])
def test_deadline_source_failure_preserves_file(
    command, source, cli, courses, monkeypatch, previous
):
    from bb_sync.blackboard.models import DeadlineEvidence

    before = file_snapshot(previous)
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(entries=[native_assignment(c)], pages=1),
    )
    monkeypatch.setattr(
        service.deadlines,
        "read_grade_deadlines",
        raise_timeout
        if source == "grades"
        else lambda p, c: [
            ("Assignment 1", DeadlineEvidence("grades", date(2026, 11, 2), "Due: Nov 2, 2026"))
        ],
    )
    monkeypatch.setattr(
        service.deadlines,
        "read_detail_deadline",
        raise_timeout
        if source == "detail"
        else lambda *args: DeadlineEvidence(
            "detail", date(2026, 11, 2), "Nov 2, 2026 12:00 PM", "12:00"
        ),
    )
    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert data[source + "_failed"] == 2 and data["content_failed"] == 0
    assert not data["due_coverage"][0][source + "_ok"]
    assert data["items" if command == "due" else "due_items"][0]["due_date"] == "2026-11-02"
    assert file_snapshot(previous) == before


# 评分列加速、失败回退和详情复核


@pytest.mark.parametrize("command", ["run", "due"])
def test_columns_preserve_checked_task_across_fallback(command, cli, previous, native_deadlines):
    """批量读取后遇接口故障，回到逐页核对时仍应按内容 ID 保留勾选。"""
    columns, details = native_deadlines
    args = ["--json", command, "--root", str(previous.parent)]
    key = "items" if command == "due" else "due_items"
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [item] = data[key]
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and coverage["columns_used"] == 1
    assert coverage["detail_pages"] == 0 and coverage["detail_dates"] == 0
    details.assert_not_called()
    assert set(item["sources"]) == {"content", "grades", "columns"}
    assert item["due_date"] == "2026-12-27" and item["due_time"] == "23:59"
    assert not item["needs_review"] and item["submission_status"] == "unknown"
    text = previous.read_text(encoding="utf-8")
    assert "23:59" in text and "保留纸质版。" in text
    previous.write_text(text.replace("- [ ] **", "- [x] **"), encoding="utf-8")

    columns.side_effect = NetworkError("评分列请求失败")
    result = cli(args)
    assert result.exit_code == 0, result.stderr
    data = result.json()
    [item] = data[key]
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and coverage["columns_used"] == 0
    assert coverage["detail_pages"] == coverage["detail_dates"] == 1
    assert set(item["sources"]) == {"content", "grades", "detail"}
    assert item["due_time"] == "23:59" and not item["needs_review"]
    text = previous.read_text(encoding="utf-8")
    assert any(line.startswith("- [x]") and "Assignment 1" in line for line in text.splitlines())
    assert "保留纸质版。" in text


@pytest.mark.parametrize("command", ["run", "due"])
def test_empty_column_and_failed_detail_protect_old_file(command, cli, previous, native_deadlines):
    from bb_sync.blackboard.columns import GradeColumn

    before = file_snapshot(previous)
    columns, details = native_deadlines
    columns.return_value = [GradeColumn("_50_1", "_10_1", None, "")]
    details.side_effect = raise_timeout
    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert columns.call_count == 1 and details.called
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert details.call_count == 2 and data["due_coverage"][0]["page_retries"] == 1
    assert data["detail_failed"] == 1 and not data["due_coverage"][0]["detail_ok"]
    assert file_snapshot(previous) == before


def test_transient_detail_after_seconds_mismatch(
    cli, previous, native_deadlines, monkeypatch, courses
):
    """正文精确到秒，评分列整分。回读失败只重试该详情，不能把秒差清成未知。"""
    from dataclasses import replace

    columns, details = native_deadlines
    entry = replace(
        native_assignment(courses[0]),
        body_text="The submission deadline is December 27, 2026, at 11:59:59 PM.",
    )
    read = Mock(
        side_effect=lambda p, c, **kw: ContentScan(
            entries=[entry] if c == courses[0] else [], pages=1, retries=int(c == courses[0])
        )
    )
    monkeypatch.setattr(service.content, "scan_content_tree", read)
    details.side_effect = [TimeoutError("超时"), details.return_value]
    result = cli(["--json", "due", "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    first, second = data["due_coverage"]
    assert read.call_count == 2 and columns.call_count == 1
    assert first["columns_status"] == "ok" and second["columns_status"] == "skipped"
    assert first["page_retries"] == first["content_retries"] == 1
    assert second["page_retries"] == second["content_retries"] == 0
    assert first["columns_used"] == 0 and first["detail_pages"] == 1
    assert details.call_count == 2 and data["due_complete"]
    [item] = data["items"]
    assert not item["date_conflict"] and item["due_time"] == "23:59:59"
    assert "2026-12-27T15:59:00.000Z" in first["column_notes"][0]


@pytest.mark.parametrize("command", ["due", "run"])
def test_unmatched_dated_column_preserves_file_and_other_conflicts(
    cli, command, courses, previous, native_deadlines, monkeypatch
):
    from dataclasses import replace
    from datetime import timedelta

    api, detail = native_deadlines
    [a] = api.return_value
    api.return_value = [
        replace(a, due_at=a.due_at + timedelta(days=1), raw="2026-12-28T15:59:00.000Z"),
        replace(a, column_id="_51_1", content_id="_20_1"),
    ]
    read = Mock(wraps=service.content.scan_content_tree)
    monkeypatch.setattr(service.content, "scan_content_tree", read)
    before = file_snapshot(previous)
    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert not data["due_complete"] and data["due_file_status"] == "skipped_incomplete"
    assert file_snapshot(previous) == before
    first, second = data["due_coverage"]
    assert first["columns_status"] == "inconsistent" and first["columns_used"] == 0
    assert first["content_rechecks"] == 1 and not second["content_rechecks"]
    assert first["unmatched_columns"] == [
        {"column_id": "_51_1", "content_id": "_20_1", "due_at": a.raw}
    ]
    assert read.call_count == 3 and api.call_count == 1
    assert detail.call_count == 1 and detail.call_args.args[2] == "_10_1"
    [known] = data["items" if command == "due" else "due_items"]
    assert known["date_conflict"] and known["needs_review"]
    assert {"columns", "grades", "detail"} <= set(known["sources"])
    assert "_20_1" in result.stderr


@pytest.mark.parametrize("command", ["due", "run"])
def test_recheck_restores_late_column_and_only_downloads_new_links_once(
    cli, command, courses, previous, native_deadlines, monkeypatch
):
    from dataclasses import replace

    from bb_sync.blackboard.models import FileItem

    api, detail = native_deadlines
    [a] = api.return_value
    api.return_value.append(replace(a, column_id="_51_1", content_id="_20_1"))
    course = courses[0]
    entries = [native_assignment(course), native_assignment(course, 2, "Assignment 2")]
    files = [FileItem(f"{i}.pdf", f"https://example.invalid/{i}", "lectures") for i in (1, 2)]
    scans = iter([1, 2])

    def content(page, c, *, collect_files, **kw):
        if c != course:
            return ContentScan(pages=1)
        n = next(scans)
        return ContentScan(entries=entries[:n], files=files[:n] if collect_files else [], pages=1)

    download = Mock(return_value=("exists", "1.pdf"))
    monkeypatch.setattr(service.content, "scan_content_tree", content)
    monkeypatch.setattr(service.downloader.DownloadSession, "download_item", download)
    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    coverage = data["due_coverage"][0]
    assert data["due_complete"] and data["due_file_status"] == "written"
    assert coverage["content_rechecks"] == 1 and not coverage["unmatched_columns"]
    assert api.call_count == 1 and detail.call_count == 2
    assert "Assignment 2" in previous.read_text(encoding="utf-8")
    assert [c.args[0] for c in download.call_args_list] == (files if command == "run" else [])


def test_only_detail_contradicts_column(cli, previous, native_deadlines, monkeypatch):
    from dataclasses import replace

    api, detail = native_deadlines
    monkeypatch.setattr(service.deadlines, "read_grade_deadlines", lambda *a: [])
    detail.return_value = replace(
        detail.return_value, day=date(2026, 12, 26), text="Dec 26, 2026 11:59 PM"
    )
    data = cli(["--json", "due", "--root", str(previous.parent)]).json()
    assert api.call_count == detail.call_count == 1
    [item] = data["items"]
    assert item["date_conflict"] and item["needs_review"] and not item["due_time"]
    assert {r["source"] for r in item["deadline_evidence"]} == {"columns", "detail"}


@pytest.mark.parametrize("command", ["due", "run"])
@pytest.mark.parametrize("content_clock", ["23:59", "23:59:59"])
def test_column_seconds_after_minute_only_detail(
    cli, command, courses, previous, native_deadlines, monkeypatch, content_clock
):
    """详情只到分钟。评分列与正文同分钟时应保留明确秒数，秒数不同仍须核对。"""
    from dataclasses import replace

    api, details = native_deadlines
    [col] = api.return_value
    raw = "2026-12-27T15:59:45.000Z"
    api.return_value = [replace(col, due_at=col.due_at.replace(second=45), raw=raw)]
    entry = replace(
        native_assignment(courses[0]),
        body_text=f"The submission deadline is December 27, 2026, at {content_clock}.",
    )
    monkeypatch.setattr(
        service.content,
        "scan_content_tree",
        lambda p, c, **kw: ContentScan(entries=[entry] if c == courses[0] else [], pages=1),
    )
    result = cli(["--json", command, "--root", str(previous.parent)])
    assert result.exit_code == 0, result.stderr
    data = result.json()
    assert api.call_count == details.call_count == 1
    assert data["due_complete"] and data["due_coverage"][0]["columns_used"] == 0
    [item] = data["items" if command == "due" else "due_items"]
    conflict = content_clock == "23:59:59"
    assert item["date_conflict"] is item["needs_review"] is conflict
    assert item["due_time"] == (None if conflict else "23:59:45")
    entries = {r["source"]: r for r in item["deadline_evidence"]}
    assert entries["columns"]["text"] == raw and entries["columns"]["time"] == "23:59:45"
    assert entries["content"]["time"] == content_clock and entries["detail"]["time"] == "23:59"
    md = previous.read_text(encoding="utf-8")
    assert "23:59:45" in md
    if conflict:
        assert "截止时间冲突" in md and "23:59:59" in md


# 首扫、冲突解除与恢复加速


@pytest.fixture(params=["announcement", "content"])
def deadline_source(request):
    return request.param


@pytest.fixture(params=["due", "run"])
def deadline_scan(request, deadline_source, cli, courses, monkeypatch, tmp_path, native_deadlines):
    """保留实际合并、评分列决策及清单写入。My Grades 仅给日期，评分列为 23:59。"""
    command = request.param
    course = courses[0]
    path = tmp_path / "due.md"
    columns, detail = native_deadlines
    original = detail.return_value

    def invoke(body, *, hour="23:59", reads=0):
        columns.reset_mock()
        detail.reset_mock()
        detail.return_value = replace(original, time=hour, text=f"Dec 27, 2026 {hour}")
        if deadline_source == "announcement":
            notice = {
                "posted_to": course.title,
                "posted_on": "December 10, 2026",
                "title": "Assignment 1",
                "body_markdown": body,
            }
            monkeypatch.setattr(service.scraper, "scrape_announcement_entries", lambda p: [notice])
        else:
            entry = replace(native_assignment(course), body_text=body)
            monkeypatch.setattr(
                service.content,
                "scan_content_tree",
                lambda p, c, **kw: ContentScan(entries=[entry] if c == course else [], pages=1),
            )
        result = cli(["--json", command, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.stderr
        data = result.json()
        assert data["due_complete"], result.stderr
        [item] = data["items" if command == "due" else "due_items"]
        assert item["content_id"] == "_10_1" and item["due_date"] == "2026-12-27"
        coverage = data["due_coverage"][0]
        columns.assert_called_once()
        assert detail.call_count == coverage["detail_pages"] == reads
        assert coverage["columns_used"] == 1 - reads
        text = path.read_text(encoding="utf-8")
        assert text.count("\n- [ ] **") == 1
        return data, item, text

    return invoke, path


@pytest.mark.parametrize(
    ("body", "early"),
    [
        (
            "Please submit Assignment 1 via the submission link posted on Blackboard "
            "by December 27, 2026 at 20:00.",
            "20:00",
        ),
        ("Deadline extension: December 27, 2026 at 20:00.", "20:00"),
        ("Assignment 1 is due December 27, 2026\nat 20:00.", "20:00"),
        ("Deadline: December 27, 2026 at noon.", "12:00"),
        (
            "No need to submit a video, but the report is due on December 27, 2026 at 20:00.",
            "20:00",
        ),
        ("无需提交纸质版，但论文截止日期为2026年12月27日20:00。", "20:00"),
    ],
    ids=["posted-link", "extension", "next-line", "noon", "waived-video", "waived-print"],
)
def test_earlier_clock_requires_detail_even_on_first_scan(
    deadline_scan, deadline_source, body, early
):
    invoke, path = deadline_scan
    for status in ("written", "unchanged"):
        before = file_snapshot(path) if path.exists() else None
        data, item, text = invoke(body, hour=early, reads=1)
        assert data["due_file_status"] == status
        if before:
            assert file_snapshot(path) == before
        assert data["date_conflicts"] == 1 and item["date_conflict"] and item["needs_review"]
        assert item["due_time"] is None and "截止时间冲突" in text
        assert not any("video" in step or "纸质版" in step for step in item["deliverables"])
        assert f"2026-12-27 {early}" in text and "2026-12-27 23:59" in text
        assert {(e["source"], e["time"]) for e in item["deadline_evidence"]} == {
            ("grades", None),
            ("columns", "23:59"),
            ("detail", early),
            (deadline_source, early),
        }

    # 原先有冲突须重新读详情，所有来源一致后才恢复评分列加速。
    resolved = "Assignment 1 is due December 27, 2026 at 23:59."
    for reads in (1, 0):
        data, item, text = invoke(resolved, reads=reads)
        assert not data["date_conflicts"] and not item["needs_review"]
        assert item["due_time"] == "23:59" and "截止时间冲突" not in text
        assert any(
            e["source"] == deadline_source and e["time"] == "23:59"
            for e in item["deadline_evidence"]
        )


@pytest.mark.parametrize(
    ("body", "dated"),
    [
        ("Assignment 1 is due on December 27, 2026, and results will be posted at 8PM.", True),
        ("Assignment 1 is due on December 27, 2026.\nResults will be posted at noon.", True),
        ("We will upload the solutions to Assignment 1 by December 27, 2026 at 20:00.", False),
        ("The submission link will be posted on December 27, 2026 at noon.", False),
    ],
    ids=["results", "results-next-line", "teacher-solutions", "link-only"],
)
def test_unrelated_clock_does_not_require_detail(deadline_scan, deadline_source, body, dated):
    invoke, _ = deadline_scan
    data, item, text = invoke(body)
    assert not data["date_conflicts"] and not item["needs_review"]
    assert item["due_time"] == "23:59" and "截止时间冲突" not in text
    stamps = [e for e in item["deadline_evidence"] if e["source"] == deadline_source]
    assert [(e["date"], e["time"]) for e in stamps] == ([("2026-12-27", None)] if dated else [])
