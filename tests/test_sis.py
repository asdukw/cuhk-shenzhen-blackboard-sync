"""SIS 课程查询的离线测试：纯解析与 CLI 契约。"""

from __future__ import annotations

import json

import pytest

from bb_sync.core.errors import UsageError
from bb_sync.sis.models import Course, LookupResult, Meeting, Option, Section
from bb_sync.sis.parsing import (
    cart_blocked_hint,
    cart_item_from_cells,
    cart_items_from_rows,
    cart_message,
    cart_message_from_html,
    cart_row_index,
    course_title_from_detail,
    extract_consent,
    format_sis_date,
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


def test_cart_item_from_cells_and_empty_cart() -> None:
    item = cart_item_from_cells(
        [
            "Y",
            "MDS 5111-L01 (1124)",
            "Python Programming",
            "Mo 18:00 - 20:50",
            "Administration Bldg E210",
            "Hongxuan CHEN",
            "3.00",
            "Enrolled",
        ]
    )
    assert item is not None
    assert item.course_code == "MDS5111"
    assert item.section == "L01"
    assert item.class_number == "1124"
    assert item.title == "Python Programming"
    assert item.units == "3.00"
    assert item.status == "Enrolled"

    assert cart_item_from_cells(["Your enrollment shopping cart is empty."]) is None
    assert cart_items_from_rows([["Your enrollment shopping cart is empty."]]) == []
    rows = [
        ["Your enrollment shopping cart is empty."],
        ["Y", "MDS 5111-L01 (1124)", "Python Programming"],
        ["Y", "DDA 5001-L02 (4540)", "Machine Learning"],
    ]
    assert cart_row_index(rows, "1124") == 1
    assert cart_row_index(rows, "4540") == 2
    assert cart_row_index(rows, "9999") is None


def test_cart_message_parsing() -> None:
    assert (
        cart_message("The class number entered is not valid for this term. Try another.")
        == "The class number entered is not valid for this term."
    )
    assert cart_message(
        "You are unable to enroll in this class at this time.  The last day to enroll has passed."
    ) == ("You are unable to enroll in this class at this time. The last day to enroll has passed.")
    assert cart_message("Shopping Cart Your enrollment shopping cart is empty.") == ""
    html = (
        "<DIV id='win0divDERIVED_SASSMSG_ERROR_TEXT$0'>"
        "<span class='SSSMSGWARNINGTEXT' id='DERIVED_SASSMSG_ERROR_TEXT$0'>"
        "You are unable to enroll in this class at this time.&nbsp; The last day to enroll has passed."
        "</span></DIV>"
    )
    assert "last day to enroll has passed" in cart_message_from_html(html)
    assert cart_message_from_html("<html></html>") == ""


def test_format_sis_date() -> None:
    assert format_sis_date("2026 September 4\n09:00") == "2026-09-04 09:00"
    assert format_sis_date("2026 September 4") == "2026-09-04"
    assert format_sis_date("TBA") == "TBA"


def test_cart_blocked_hint_explains_term_mismatch() -> None:
    hint = cart_blocked_hint(
        message="The class number entered is not valid for this term. Try another.",
        term_label="2026-27 Term 1",
    )
    assert "2026-27 Term 1" in hint
    assert "不属于该学期" in hint
    assert "同一条命令" in hint

    with_window = cart_blocked_hint(
        message="The class number entered is not valid for this term.",
        term_label="2026-27 Term 1",
        window="2026-09-04 09:00 - 17:00",
    )
    assert "2026-09-04 09:00 - 17:00" in with_window

    closed = cart_blocked_hint(
        message="You are unable to enroll in this class at this time. The last day to enroll has passed.",
        term_label="2026-27 Term 1",
    )
    assert "选课已经截止" in closed

    assert cart_blocked_hint(message="Something else happened.", term_label="2026-27 Term 1") == ""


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


def _sample_cart():
    from bb_sync.sis.models import Cart, CartItem

    return Cart(
        term_label="2026-27 Term 2",
        items=[
            CartItem(
                course_code="MDS5111",
                title="Python Programming",
                section="L01",
                component="",
                class_number="1124",
                days_times="Mo 18:00 - 20:50",
                room="Administration Bldg E210",
                instructor="Hongxuan CHEN",
                units="3.00",
                status="",
            )
        ],
    )


def test_sis_cart_json_output(cli, monkeypatch) -> None:
    from bb_sync.commands import sis as sis_cmd

    calls: dict[str, object] = {}

    def fake_cart_action(
        *,
        action: str,
        class_number: str | None,
        console,
        headed: bool,
        keep_open: bool,
    ):
        calls.update(
            action=action,
            class_number=class_number,
            headed=headed,
            keep_open=keep_open,
            json_mode=console.json_mode,
        )
        return _sample_cart()

    monkeypatch.setattr(sis_cmd, "_cart_action", fake_cart_action)
    result = cli(["--json", "--quiet", "sis", "cart"])
    assert result.exit_code == 0
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["term"] == "2026-27 Term 2"
    assert payload["count"] == 1
    assert payload["items"][0]["course_code"] == "MDS5111"
    assert calls == {
        "action": "cart",
        "class_number": None,
        "headed": False,
        "keep_open": False,
        "json_mode": True,
    }


def test_sis_add_and_remove_pass_class_number(cli, monkeypatch) -> None:
    from bb_sync.commands import sis as sis_cmd
    from bb_sync.sis.models import CartChange

    seen: list[tuple[str, str | None]] = []

    def fake_cart_action(
        *,
        action: str,
        class_number: str | None,
        console,
        headed: bool,
        keep_open: bool,
    ):
        seen.append((action, class_number))
        cart = _sample_cart()
        return CartChange(
            action=action,
            term_label=cart.term_label,
            message="The class number entered is not valid for this term.",
            cart=cart,
        )

    monkeypatch.setattr(sis_cmd, "_cart_action", fake_cart_action)

    added = cli(["--json", "sis", "add", "1124"])
    assert added.exit_code == 0
    payload = json.loads(added.stdout)
    assert payload["action"] == "add"
    assert payload["message"].startswith("The class number entered is not valid")
    assert payload["count"] == 1

    removed = cli(["--json", "sis", "remove", " 1124 "])
    assert removed.exit_code == 0
    assert json.loads(removed.stdout)["action"] == "remove"
    assert seen == [("add", "1124"), ("remove", "1124")]


def test_sis_cart_human_output(cli, monkeypatch) -> None:
    from bb_sync.commands import sis as sis_cmd

    monkeypatch.setattr(sis_cmd, "_cart_action", lambda **kwargs: _sample_cart())
    result = cli(["sis", "cart"])
    assert result.exit_code == 0
    assert "Shopping Cart  2026-27 Term 2" in result.stdout
    assert "MDS5111 L01(1124)  Python Programming" in result.stdout
    assert "Mo 18:00 - 20:50 | Administration Bldg E210 | Hongxuan CHEN | 3.00" in result.stdout


def test_sis_add_rejected_exits_nonzero_with_hint(cli, monkeypatch) -> None:
    """SIS 拒绝时以非零退出码结束，stdout 保持为空，提示走 stderr。"""
    from bb_sync.commands import sis as sis_cmd
    from bb_sync.sis.models import CartChange

    hint = "购物车现在对应 2026-27 Term 1，这门课不属于该学期。"

    monkeypatch.setattr(
        sis_cmd,
        "_cart_action",
        lambda **kwargs: CartChange(
            action="add",
            term_label="2026-27 Term 1",
            message="The class number entered is not valid for this term.",
            cart=_sample_cart(),
            hint=hint,
        ),
    )
    result = cli(["sis", "add", "1124"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert hint in result.stderr


def test_sis_empty_cart_human_output(cli, monkeypatch) -> None:
    from bb_sync.commands import sis as sis_cmd
    from bb_sync.sis.models import Cart

    monkeypatch.setattr(
        sis_cmd,
        "_cart_action",
        lambda **kwargs: Cart(term_label="2026-27 Term 2", items=[]),
    )
    result = cli(["sis", "cart"])
    assert result.exit_code == 0
    assert "购物车为空" in result.stdout


def test_sis_lookup_uses_connect_context_manager(monkeypatch) -> None:
    """``_lookup`` 通过服务层与 connect 上下文管理器取独立页面，清理发生在 Playwright 退出前。"""
    from bb_sync.commands import sis as sis_cmd
    from bb_sync.core.output import Console
    from bb_sync.sis import service as sis_service

    events: list[str] = []
    page = object()

    class _SessionContext:
        def __enter__(self):
            return object()

        def __exit__(self, *exc: object) -> bool:
            return False

    class _PlaywrightContext:
        def __enter__(self):
            events.append("pw_enter")
            return object()

        def __exit__(self, *exc: object) -> bool:
            events.append("pw_exit")
            return False

    class _ConnectContext:
        def __enter__(self):
            events.append("connect_enter")
            return (object(), object(), page)

        def __exit__(self, *exc: object) -> bool:
            events.append("connect_exit")
            return False

    class _FakeClient:
        def __init__(self, got_page, console, headed: bool) -> None:
            assert got_page is page

        def lookup(self, codes, *, term: str, career: str) -> LookupResult:
            assert (term, career) == ("current", "Undergraduate")
            return _sample_result()

    monkeypatch.setattr(sis_service, "browser_session", lambda *a, **k: _SessionContext())
    monkeypatch.setattr(sis_service, "sync_playwright", lambda: _PlaywrightContext())
    monkeypatch.setattr(sis_service, "connect", lambda *a, **k: _ConnectContext())
    monkeypatch.setattr(sis_service, "SisClient", _FakeClient)

    result = sis_cmd._lookup(
        [],
        term="current",
        career="Undergraduate",
        console=Console(quiet=True),
        headed=False,
        keep_open=False,
    )
    assert result == _sample_result()
    assert events == ["pw_enter", "connect_enter", "connect_exit", "pw_exit"]
