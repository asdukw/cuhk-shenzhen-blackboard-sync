"""SIS 课程查询的离线测试：纯解析与 CLI 契约。"""

from __future__ import annotations

import json

import pytest

from bb_sync.core.errors import UsageError
from bb_sync.sis.models import Course, LookupResult, Meeting, Option, Section
from bb_sync.sis.parsing import (
    course_title_from_detail,
    extract_consent,
    meetings_from_rows,
    parse_course_code,
    parse_optional_int,
    parse_section_label,
    resolve_career,
    resolve_term,
)


def _terms() -> list[Option]:
    return [
        Option("2650", "2026-27 Summer Session"),
        Option("2610", "2026-27 Term 1"),
        Option("2620", "2026-27 Term 2"),
        Option("2750", "2027-28 Summer Session"),
        Option("2710", "2027-28 Term 1"),
        Option("2720", "2027-28 Term 2"),
    ]


def _careers() -> list[Option]:
    return [
        Option("", ""),
        Option("RPG", "Postgraduate Research"),
        Option("TPG", "Postgraduate Taught"),
        Option("UG", "Undergraduate"),
    ]


def _sample_result() -> LookupResult:
    section = Section(
        section="L01",
        component="LEC",
        class_number="1124",
        status="Open",
        campus="Main Campus",
        instruction_mode="In Person",
        capacity=95,
        enrolled=0,
        available_seats=95,
        waitlist_capacity=0,
        waitlist_total=0,
        consent="",
        meetings=[
            Meeting(
                days_times="Mo 18:00 - 20:50",
                room="Administration Bldg E210",
                instructor="Hongxuan CHEN",
                dates="2027/01/11 - 2027/05/14",
            )
        ],
    )
    course = Course(
        code="MDS5111",
        title="Python Programming",
        units="3 units",
        grading_basis="Graded",
        description="Learn data science using Python.",
        textbook="Textbooks to be determined",
        sections=[section],
    )
    return LookupResult(
        term_code="2620",
        term_label="2026-27 Term 2",
        career_code="TPG",
        career_label="Postgraduate Taught",
        courses=[course],
    )


def test_parse_course_code_accepts_common_formats() -> None:
    assert parse_course_code("MDS5111").code == "MDS5111"
    assert parse_course_code("mds-5111").code == "MDS5111"
    assert parse_course_code("MDS 5111").subject == "MDS"
    assert parse_course_code("MDS 5111").number == "5111"


@pytest.mark.parametrize("value", ["", "MDS", "MDS-511", "MDS51111", "MDSXXX"])
def test_parse_course_code_rejects_invalid_values(value: str) -> None:
    with pytest.raises(UsageError, match="课程代码格式不正确"):
        parse_course_code(value)


def test_resolve_term_current_next_and_aliases() -> None:
    terms = _terms()
    assert resolve_term("current", terms, selected="2610").label == "2026-27 Term 1"
    assert resolve_term("next", terms, selected="2610").value == "2620"
    assert resolve_term("next", terms, selected="2620").value == "2650"
    assert resolve_term("next", terms, selected="2650").value == "2710"
    assert resolve_term("2620", terms, selected="2610").label == "2026-27 Term 2"
    assert resolve_term("2026-27-2", terms, selected="2610").value == "2620"
    assert resolve_term("2026-27-summer", terms, selected="2610").value == "2650"
    assert resolve_term("2026-27 term 2", terms, selected="2610").value == "2620"


def test_resolve_term_rejects_unknown_choice() -> None:
    with pytest.raises(UsageError, match="找不到学期"):
        resolve_term("2030-31-2", _terms(), selected="2610")


def test_resolve_career_accepts_code_or_label() -> None:
    careers = _careers()
    assert resolve_career("tpg", careers).label == "Postgraduate Taught"
    assert resolve_career("Postgraduate Taught", careers).value == "TPG"
    with pytest.raises(UsageError, match="找不到 career"):
        resolve_career("nope", careers)


def test_parse_section_label_and_title_and_consent() -> None:
    assert parse_section_label("L01-LEC(1124)").__dict__ == {
        "section": "L01",
        "component": "LEC",
        "class_number": "1124",
    }
    assert parse_section_label("P01-PRA(1243)").section == "P01"
    assert parse_section_label("L01 - LEC (1124)").class_number == "1124"
    with pytest.raises(ValueError, match="无法解析教学班标题"):
        parse_section_label("L01")
    assert course_title_from_detail("MDS 5111 - L01 Python Programming", "L01") == (
        "Python Programming"
    )
    assert course_title_from_detail("MDS 5111 - L01 - Python Programming", "L01") == (
        "Python Programming"
    )
    assert course_title_from_detail("MDS 5921 - P01 Capstone Project (II)", "P01") == (
        "Capstone Project (II)"
    )
    body = (
        "Enrollment Information Add Consent Department Consent Required "
        "Class Availability Class Capacity Wait List Capacity 50 0"
    )
    assert extract_consent(body) == "Department Consent Required"
    assert extract_consent("Class Availability Class Capacity 95 0") == ""
    assert extract_consent("Add Consent: Department Consent Required Class Availability") == (
        "Department Consent Required"
    )
    assert extract_consent("Add Consent Class Availability Class Capacity") == ""
    assert extract_consent("Add Consent No Special Consent Required Class Availability") == ""


def test_meetings_from_rows_preserves_empty_room() -> None:
    meetings = meetings_from_rows(
        [
            ["Mo 18:00 - 20:50", "", "Hongxuan CHEN", "2027/01/11 - 2027/05/14"],
            ["TBA", "TBA"],
        ]
    )
    assert len(meetings) == 1
    assert meetings[0].room == ""
    assert meetings[0].instructor == "Hongxuan CHEN"


def test_parse_optional_int() -> None:
    assert parse_optional_int("95") == 95
    assert parse_optional_int(" 0 ") == 0
    assert parse_optional_int("1,234") == 1234
    assert parse_optional_int("TBA") is None
    assert parse_optional_int("") is None


def test_lookup_result_as_dict_has_stable_shape() -> None:
    payload = _sample_result().as_dict()
    assert payload["term"] == {"code": "2620", "label": "2026-27 Term 2"}
    assert payload["career"] == {"code": "TPG", "label": "Postgraduate Taught"}
    course = payload["courses"][0]
    assert course["code"] == "MDS5111"
    assert course["units"] == "3 units"
    assert course["grading_basis"] == "Graded"
    section = course["sections"][0]
    assert section["section"] == "L01"
    assert section["capacity"] == 95
    assert section["consent"] == ""
    assert section["meetings"][0]["instructor"] == "Hongxuan CHEN"


def test_sis_course_help_and_validation(cli) -> None:
    root = cli(["--help"])
    assert root.exit_code == 0
    assert "sis" in root.stdout

    group = cli(["sis", "--help"])
    assert group.exit_code == 0
    assert "course" in group.stdout

    result = cli(["sis", "course", "--help"])
    assert result.exit_code == 0
    assert "--term" in result.stdout
    assert "--career" in result.stdout

    bad = cli(["sis", "course", "not-a-code"])
    assert bad.exit_code == 2
    assert bad.stdout == ""
    assert "课程代码格式不正确" in bad.stderr


def test_sis_course_json_output(cli, monkeypatch) -> None:
    from bb_sync.commands import sis as sis_cmd

    calls: dict[str, object] = {}

    def fake_lookup(
        codes,
        *,
        term: str,
        career: str,
        console,
        headed: bool,
        keep_open: bool,
    ) -> LookupResult:
        calls.update(
            codes=[code.code for code in codes],
            term=term,
            career=career,
            headed=headed,
            keep_open=keep_open,
            json_mode=console.json_mode,
        )
        return _sample_result()

    monkeypatch.setattr(sis_cmd, "_lookup", fake_lookup)
    result = cli(
        [
            "--json",
            "--quiet",
            "sis",
            "course",
            "mds-5111",
            "--term",
            "next",
            "--career",
            "Postgraduate Taught",
        ]
    )
    assert result.exit_code == 0
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["courses"][0]["code"] == "MDS5111"
    assert payload["courses"][0]["sections"][0]["meetings"][0]["room"] == (
        "Administration Bldg E210"
    )
    assert calls == {
        "codes": ["MDS5111"],
        "term": "next",
        "career": "Postgraduate Taught",
        "headed": False,
        "keep_open": False,
        "json_mode": True,
    }


def test_sis_course_human_output(cli, monkeypatch) -> None:
    from bb_sync.commands import sis as sis_cmd

    monkeypatch.setattr(sis_cmd, "_lookup", lambda *args, **kwargs: _sample_result())
    result = cli(["sis", "course", "MDS5111", "--term", "2026-27-2"])
    assert result.exit_code == 0
    assert "MDS5111  Python Programming" in result.stdout
    assert "2026-27 Term 2 | Postgraduate Taught | 3 units | 评分方式：Graded" in result.stdout
    assert "L01-LEC(1124) | Open | In Person | Main Campus" in result.stdout
    assert "Mo 18:00 - 20:50 | 地点：Administration Bldg E210" in result.stdout
    assert "已选 0 / 95 | 余量 95 | Waitlist 0 / 0" in result.stdout
