"""核对多来源待办与本地生成文件对课程退役判定的影响。"""

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from bb_sync.blackboard.models import Course, CourseGrades, DeadlineEvidence, DueItem
from bb_sync.core import activity, grades
from bb_sync.core.content_tasks import parse_content_tasks
from conftest import paper_entry

_COURSE = Course("_1_1", "CEC5000")
_PAPER = DueItem(_COURSE.bb_id, _COURSE.code, _COURSE.title, "Paper", None)
_OLD = date(2026, 9, 1)
_TODAY = date(2026, 12, 20)
_RECENT = date(2026, 12, 19)
_FUTURE = date(2026, 12, 21)


@pytest.mark.parametrize("window", [True, False])
@pytest.mark.parametrize("end", [_RECENT, _TODAY, _FUTURE])
def test_window_or_conflicting_dates_protect_active_course(window: bool, end: date) -> None:
    if window:
        item = replace(_PAPER, due_window=(_OLD, end))
    else:
        item = replace(
            _PAPER,
            date_conflict=True,
            deadline_evidence=(
                DeadlineEvidence("content", _OLD, "纸质版"),
                DeadlineEvidence("content", end, "电子版"),
                DeadlineEvidence("grades", None, "待定"),
            ),
        )
    signal = activity.CourseActivitySignal(_COURSE, due_items=[item], local_material_date=_OLD)
    store, stale = activity.evaluate_courses({}, [signal], stale_days=30, today=_TODAY)
    assert stale == []
    assert activity.has_future_deadline([item], today=_TODAY) == (end >= _TODAY)
    assert store[_COURSE.bb_id].last_activity_at == (end if end <= _TODAY else _OLD).isoformat()

    # 所有候选日期都过期且之后一直没有更新，仍正常提示退役。
    later, stale = activity.evaluate_courses(store, [signal], stale_days=30, today=date(2027, 2, 1))
    assert later[_COURSE.bb_id].last_activity_at == end.isoformat()
    assert [entry.course_id for entry in stale] == [_COURSE.bb_id]


def test_digest_preserves_single_date_and_ignores_repeated_sources() -> None:
    item = replace(_PAPER, due_date=_OLD)
    content = DeadlineEvidence("content", _OLD, "纸质版")
    grades_row = DeadlineEvidence("grades", _OLD, "电子版")
    # v2.10.0 的普通单日任务摘要，升级不应把旧课误判成刚刚更新。
    assert activity._due_digest([item]) == "ac00163ccf32a7b6"
    corroborated = replace(item, deadline_evidence=(content, grades_row))
    assert activity._due_digest([corroborated]) == activity._due_digest([item])
    conflicting = replace(grades_row, day=_FUTURE)
    first = replace(item, deadline_evidence=(content, conflicting))
    second = replace(item, deadline_evidence=(conflicting, content, conflicting))
    assert activity._due_digest([first]) == activity._due_digest([second])
    assert activity.has_future_deadline([first], today=_TODAY)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (replace(_PAPER, due_time="12:00"), replace(_PAPER, due_time="17:00")),
        (replace(_PAPER, due_window=(_OLD, _RECENT)), replace(_PAPER, due_window=(_OLD, _FUTURE))),
        (
            replace(_PAPER, deadline_evidence=(DeadlineEvidence("content", _OLD, "", "12:00"),)),
            replace(_PAPER, deadline_evidence=(DeadlineEvidence("content", _OLD, "", "17:00"),)),
        ),
    ],
)
def test_deadline_change_only_advances_activity_after_complete_scan(
    before: DueItem, after: DueItem
) -> None:
    signal = activity.CourseActivitySignal(_COURSE, due_items=[before])
    old = activity.update_course_activity(None, signal, today=_OLD)
    changed = replace(signal, due_items=[after])
    partial = activity.update_course_activity(
        old, replace(changed, due_complete=False), today=_TODAY
    )
    assert partial.due_digest == old.due_digest
    assert partial.last_activity_at == old.last_activity_at
    complete = activity.update_course_activity(partial, changed, today=_TODAY)
    assert complete.due_digest != old.due_digest
    assert complete.last_activity_at == _TODAY.isoformat()


def test_exported_grades_are_not_new_course_material(tmp_path: Path) -> None:
    folder = tmp_path / "CEC5000"
    report = CourseGrades(_COURSE.bb_id, _COURSE.code, _COURSE.title)
    grades.write_grades_markdown(folder / "grades.md", report)
    assert activity.latest_course_material_date(folder) is None
    # 课件目录下同名的附件仍是课程资料。
    note = folder / "lectures" / "grades.md"
    note.parent.mkdir()
    note.write_text("评分说明", encoding="utf-8")
    assert activity.latest_course_material_date(folder) == date.fromtimestamp(note.stat().st_mtime)


def test_stale_hint_isolates_the_old_semester() -> None:
    old = Course("_100_1", "CSC5010: ML (2025-26 Term 1)")
    new = Course("_200_1", "CSC5010: ML (2026-27 Term 1)")
    assignment = DueItem(new.bb_id, new.code, new.title, "HW", _FUTURE)
    signals = [
        activity.CourseActivitySignal(old, local_material_date=_OLD),
        activity.CourseActivitySignal(new, local_material_date=_OLD, due_items=[assignment]),
    ]
    _, stale = activity.evaluate_courses({}, signals, stale_days=30, today=_TODAY)
    assert [c.course_id for c in stale] == [old.bb_id]
    hint = activity.format_stale_hint(stale, 30)
    assert old.title in hint and new.title not in hint and "110 天" in hint
    assert "bb-sync course retire _100_1" in hint and "course retire CSC5010" not in hint
    assert activity.filter_retired_courses([old, new], [old.bb_id]) == ([new], [old])
    assert activity.filter_retired_courses([old, new], [old.code]) == ([], [old, new])
    legacy = replace(stale[0], course_id="")
    assert "bb-sync course retire CSC5010" in activity.format_stale_hint([legacy], 30)


def _paper(body: str) -> DueItem:
    entry = replace(paper_entry(_COURSE), body_text=f"各门课分别提交一篇论文。{body}")
    [item] = parse_content_tasks([entry], _COURSE, today=_TODAY)
    return item


@pytest.mark.parametrize(
    "second",
    ["请于2026年12月09日前提交电子版。", "电子版提交时间为2026年12月07-08日。"],
)
def test_multistep_delivery_protects_until_last_window_closes(second: str) -> None:
    item = _paper("纸质版提交时间为2026年12月20-21日课堂上。" + second)
    assert item.content_snapshot and len(item.content_snapshot.steps) == 2
    assert not item.due_date and not item.due_window and not item.deadline_evidence
    assert item.needs_review
    signal = activity.CourseActivitySignal(_COURSE, due_items=[item], local_material_date=_OLD)
    store = {}
    for day in (_RECENT, _TODAY, _FUTURE):
        assert activity.has_future_deadline([item], today=day)
        store, stale = activity.evaluate_courses(store, [signal], stale_days=30, today=day)
        assert not stale
    assert store[_COURSE.bb_id].last_activity_at == _FUTURE.isoformat()
    later = date(2027, 2, 1)
    assert not activity.has_future_deadline([item], today=later)
    _, stale = activity.evaluate_courses(store, [signal], stale_days=30, today=later)
    assert [s.course_id for s in stale] == [_COURSE.bb_id]


def test_undated_submission_does_not_imply_the_course_is_over() -> None:
    item = _paper("请交纸质版，具体日期待定。")
    assert item.needs_review and not item.due_date
    signal = activity.CourseActivitySignal(_COURSE, due_items=[item], local_material_date=_OLD)
    records, stale = activity.evaluate_courses({}, [signal], stale_days=30, today=_TODAY)
    assert stale == []
    assert records[_COURSE.bb_id].last_activity_at == _OLD.isoformat()


@pytest.mark.parametrize("change", ["requirements", "delivery", "step-time", "step-end"])
def test_content_changes_only_count_on_complete_scans(change: str) -> None:
    paper = _paper("纸质版提交时间为2026年9月10-11日课堂上。字数不低于2000字。")
    assert paper.content_snapshot and paper.requirements and paper.deliverables
    if change == "requirements":
        changed = _paper("纸质版提交时间为2026年9月10-11日课堂上。字数不低于3500字。")
        assert paper.due_text == changed.due_text and paper.requirements != changed.requirements
    elif change == "delivery":
        changed = replace(paper, deliverables=(*paper.deliverables, "另交电子版"))
    else:
        [step] = paper.content_snapshot.steps
        update = (
            replace(step, time="18:00")
            if change == "step-time"
            else replace(step, end=date(2026, 9, 12))
        )
        changed = replace(paper, content_snapshot=replace(paper.content_snapshot, steps=(update,)))

    first = activity.CourseActivitySignal(_COURSE, due_items=[paper])
    old, stale = activity.evaluate_courses({}, [first], stale_days=30, today=_RECENT)
    assert len(stale) == 1
    activity.save_activity_store(old)
    current = replace(first, due_items=[changed])
    partial, stale = activity.evaluate_courses(
        activity.load_activity_store(),
        [replace(current, due_complete=False)],
        stale_days=30,
        today=_TODAY,
    )
    assert (
        not stale and partial[_COURSE.bb_id].last_activity_at == old[_COURSE.bb_id].last_activity_at
    )
    fresh, stale = activity.evaluate_courses(partial, [current], stale_days=30, today=_TODAY)
    assert not stale and fresh[_COURSE.bb_id].last_activity_at == _TODAY.isoformat()
    repeat, _ = activity.evaluate_courses(fresh, [current], stale_days=30, today=_FUTURE)
    assert repeat[_COURSE.bb_id].last_activity_at == _TODAY.isoformat()


def test_legacy_record_establishes_content_baseline_without_refresh() -> None:
    item = replace(_PAPER, due_date=_OLD, requirements=("2000 words", "PDF"))
    signal = activity.CourseActivitySignal(_COURSE, due_items=[item])
    raw = activity.update_course_activity(None, signal, today=_OLD).as_dict()
    raw.pop("content_digest", None)
    legacy = activity.CourseActivityRecord.from_dict(_COURSE.bb_id, raw)
    assert legacy
    same = activity.update_course_activity(legacy, signal, today=_RECENT)
    assert same.last_activity_at == _OLD.isoformat()
    reordered = replace(item, requirements=("PDF", "2000   words", "PDF"))
    again = activity.update_course_activity(
        same, replace(signal, due_items=[reordered]), today=_TODAY
    )
    assert again.last_activity_at == _OLD.isoformat()
    changed = replace(item, requirements=())
    final = activity.update_course_activity(
        again, replace(signal, due_items=[changed]), today=_FUTURE
    )
    assert final.last_activity_at == _FUTURE.isoformat()


def test_failed_download_only_defers_reminder_for_that_course() -> None:
    other = Course("_2_1", "CEC5010")
    signal = activity.CourseActivitySignal(_COURSE, local_material_date=_OLD, download_failed=True)
    healthy = activity.CourseActivitySignal(other, local_material_date=_OLD)
    store, stale = activity.evaluate_courses({}, [signal, healthy], stale_days=30, today=_TODAY)
    assert [entry.course_id for entry in stale] == [other.bb_id]
    assert store[_COURSE.bb_id].last_activity_at == _OLD.isoformat()
    retry = replace(signal, download_failed=False, downloaded=1)
    store, stale = activity.evaluate_courses(store, [retry], stale_days=30, today=_FUTURE)
    assert not stale and store[_COURSE.bb_id].last_activity_at == _FUTURE.isoformat()


def test_course_marker_is_not_course_material(tmp_path: Path) -> None:
    (tmp_path / ".bb-sync-course.json").write_text("{}", encoding="utf-8")
    assert activity.latest_course_material_date(tmp_path) is None


@pytest.mark.parametrize(
    "body",
    [
        "电子版请于2026年9月1日提交。纸质版提交时间待定。",
        "纸质版请于2026年9月1日提交。电子版请于下周提交。",
    ],
)
def test_undated_copy_is_not_hidden_by_past_deadline(body: str) -> None:
    item = _paper(body)
    assert len(item.deliverables) == 2 and item.content_snapshot
    assert len(item.content_snapshot.steps) == 1
    signal = activity.CourseActivitySignal(_COURSE, due_items=[item], local_material_date=_OLD)
    _, stale = activity.evaluate_courses({}, [signal], stale_days=30, today=_TODAY)
    assert not stale


def test_delivery_relative_to_past_paper_copy_can_retire() -> None:
    item = _paper("请在提交纸质版前上传电子版。纸质版请于2026年9月1日提交。")
    assert len(item.deliverables) == 2 and item.content_snapshot
    signal = activity.CourseActivitySignal(_COURSE, due_items=[item], local_material_date=_OLD)
    _, stale = activity.evaluate_courses({}, [signal], stale_days=30, today=_TODAY)
    assert len(stale) == 1
