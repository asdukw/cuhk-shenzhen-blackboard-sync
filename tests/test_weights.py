"""手动权重（配置 weights）与旧学期遗留行过滤的离线测试。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from bb_sync.blackboard.grades_parsing import (
    TOTAL_TOLERANCE,
    build_total_check,
    is_stale_upcoming,
    parse_grade_due_date,
    parse_gradebook,
    parse_term_start,
    visible_graded_sum,
)
from bb_sync.blackboard.models import (
    Course,
    CourseGrades,
    GradeItem,
    GradeSummary,
    WeightCategory,
    WeightsInfo,
)
from bb_sync.core.config import Settings, load_settings
from bb_sync.core.errors import ConfigError
from bb_sync.core.weights import apply_weights, weights_for_course


def _course(code: str = "CSC5010", title: str | None = None) -> Course:
    return Course(
        bb_id="_18482_1",
        title=title or f"{code} Artificial Intelligence",
    )


def _info(categories: dict[str, float], source: str = "config:CSC5010") -> WeightsInfo:
    rows = tuple(WeightCategory(name=name, weight=weight) for name, weight in categories.items())
    total = round(sum(categories.values()), 2)
    return WeightsInfo(source=source, status="parsed", categories=rows, total_weight=total)


def _item(
    title: str,
    *,
    grade: str = "",
    points: str = "/100",
    category: str = "",
    published: bool = True,
) -> GradeItem:
    return GradeItem(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        title=title,
        status="graded" if grade else "upcoming",
        grade=grade,
        points_possible=points,
        category=category,
        published=published,
    )


# ---------------------------------------------------------------- 配置校验


def test_settings_weights_normalizes_course_case_and_percent_strings() -> None:
    settings = Settings.model_validate(
        {
            "weights": {
                "csc5010": {"Homework": 30, "Midterm": "20%", "Project": 50.0},
            }
        }
    )
    assert settings.weights == {
        "CSC5010": {"Homework": 30.0, "Midterm": 20.0, "Project": 50.0},
    }


def test_settings_weights_accepts_empty_and_null() -> None:
    assert Settings.model_validate({"weights": None}).weights == {}
    assert Settings.model_validate({"weights": {}}).weights == {}


@pytest.mark.parametrize(
    "weights",
    [
        {"CSC5010": {"Homework": -1}},
        {"CSC5010": {"Homework": 101}},
        {"CSC5010": {"Homework": True}},
        {"CSC5010": {"Homework": "abc"}},
        {"CSC5010": ["Homework 30"]},
        {"CSC5010": "Homework"},
        ["CSC5010"],
    ],
)
def test_settings_weights_rejects_invalid_values(weights: object) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"weights": weights})


def test_load_settings_invalid_weights_raises_config_error(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("weights:\n  CSC5010:\n    Homework: -5\n", encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_settings(cfg)
    assert "weights" in excinfo.value.hint


def test_config_set_rejects_three_level_weights_key_without_corrupting(
    tmp_path: Path,
) -> None:
    from bb_sync.core import config_store

    cfg = tmp_path / "config.yaml"
    cfg.write_text("weights: {}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="三层配置"):
        config_store.apply_to_file(cfg, "weights.CSC5010.Homework", "30")
    assert cfg.read_text(encoding="utf-8") == "weights: {}\n"


# ---------------------------------------------------------------- 配置权重查找


def test_weights_for_course_matches_code_slug_and_title_without_100_warning() -> None:
    configured = {
        "CSC5010": {"Homework": 30, "Midterm": 20},
    }
    info = weights_for_course(configured, _course())
    assert info is not None
    assert info.source == "config:CSC5010"
    assert info.status == "parsed"
    assert [(c.name, c.weight) for c in info.categories] == [("Homework", 30.0), ("Midterm", 20.0)]
    assert info.total_weight == 50.0
    assert "合计 50%" in info.detail

    by_slug = weights_for_course(
        {"CSC5010_AI": {"Project": 100}}, Course("_1", "CSC5010", slug="CSC5010_AI")
    )
    assert by_slug is not None and by_slug.source == "config:CSC5010_AI"


def test_weights_for_course_missing_or_empty_returns_none() -> None:
    assert weights_for_course({"MDS5020": {"Assignments": 100}}, _course()) is None
    assert weights_for_course({"CSC5010": {}}, _course()) is None
    assert weights_for_course({}, _course()) is None


# ---------------------------------------------------------------- 归因与估算


def test_apply_weights_attributes_items_and_estimates() -> None:
    grades = CourseGrades(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        items=[
            _item("Homework 1", grade="90"),
            _item("Homework 2", grade="80"),
            _item("Midterm Exam", grade="70"),
            _item("Project 1", grade="", published=False),
        ],
    )
    result = apply_weights(
        grades,
        _info({"Homework": 30, "Midterm": 20, "Project": 50}),
    )

    assert [item.weight_category for item in result.items] == [
        "Homework",
        "Homework",
        "Midterm",
        "Project",
    ]
    assert [item.weight_percent for item in result.items] == [30.0, 30.0, 20.0, 50.0]
    info = result.weights
    assert info is not None and info.estimate is not None
    estimate = info.estimate
    assert estimate.available is True
    assert estimate.graded_weight == 50.0
    assert estimate.earned_weight == 39.5
    assert estimate.current_score == 79.0
    assert estimate.unmatched_weight == 0.0
    assert estimate.ungraded_weight == 50.0
    assert estimate.unmapped_items == ()
    assert "估算" in estimate.note and "非官方" in estimate.note


def test_apply_weights_uses_item_category_field_and_chinese_categories() -> None:
    grades = CourseGrades(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        items=[
            _item("Project 1", grade="88", category="Assignment"),
            _item("作业1", grade="80"),
            _item("期中考试", grade="60"),
            _item("期末项目", grade="95"),
        ],
    )
    result = apply_weights(
        grades,
        _info({"Assignment": 40, "作业": 10, "期中考试": 20, "期末项目": 30}),
    )
    assert [item.weight_category for item in result.items] == [
        "Assignment",
        "作业",
        "期中考试",
        "期末项目",
    ]
    estimate = result.weights.estimate if result.weights else None
    assert estimate is not None
    assert estimate.unmapped_items == ()
    # 40*.88 + 10*.80 + 20*.60 + 30*.95 = 83.7
    assert estimate.current_score == 83.7


def test_apply_weights_reports_unmatched_and_unmapped_items() -> None:
    grades = CourseGrades(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        items=[
            _item("Homework 1", grade="90"),
            _item("Quiz Exam", grade="80"),
        ],
    )
    result = apply_weights(
        grades,
        _info({"Homework": 30, "Lab": 30, "Quiz": 20, "Exam": 20}),
    )
    assert result.items[0].weight_category == "Homework"
    # 「Quiz Exam」同时命中 Quiz / Exam，长度相同 → 歧义，不硬塞。
    assert result.items[1].weight_category == ""
    assert result.items[1].weight_percent is None
    estimate = result.weights.estimate if result.weights else None
    assert estimate is not None
    assert estimate.unmatched_weight == 70.0
    assert estimate.ungraded_weight == 0.0
    assert estimate.unmapped_items == ("Quiz Exam",)
    assert estimate.current_score == 90.0


def test_apply_weights_without_categories_keeps_page_data() -> None:
    grades = CourseGrades(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        items=[_item("Homework 1", grade="90")],
    )
    info = WeightsInfo(source="config:CSC5010", status="parsed")
    result = apply_weights(grades, info)
    assert result.items[0].weight_category == ""
    assert result.items[0].weight_percent is None
    returned = result.weights
    assert returned is not None
    assert returned.estimate is None


def test_apply_weights_parses_percent_and_ratio_scores() -> None:
    grades = CourseGrades(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        items=[
            _item("Homework 1", grade="80%", points=""),
            _item("Homework 2", grade="90/100", points=""),
            _item("Homework 3", grade="70", points=""),
        ],
    )
    result = apply_weights(grades, _info({"Homework": 100}))
    estimate = result.weights.estimate if result.weights else None
    assert estimate is not None
    # 只有前两项有可用百分比，第三项缺满分的分数不猜造；平均 (80+90)/2 = 85。
    assert estimate.current_score == 85.0
    assert estimate.graded_weight == 100.0


# ---------------------------------------------------------------- 旧学期遗留行规则


def test_parse_term_start_and_due_date_variants() -> None:
    assert parse_term_start("2026-27 Term 1 CSC5010 Artificial Intelligence") == date(2026, 9, 1)
    assert parse_term_start("2025-26 Term 2 DDA5002") == date(2026, 1, 1)
    assert parse_term_start("2025-26 Summer Session") is None
    assert parse_term_start("2026-27 Term 3") == date(2027, 5, 1)
    assert parse_term_start("CSC5010 Artificial Intelligence") is None
    assert parse_grade_due_date("MAR 1, 2026") == date(2026, 3, 1)
    assert parse_grade_due_date("Dec 26, 2026 11:59 PM") == date(2026, 12, 26)
    assert parse_grade_due_date("2026-05-17") == date(2026, 5, 17)
    assert parse_grade_due_date("—") is None


def test_stale_upcoming_is_hidden_by_default_and_marked_when_included() -> None:
    course = _course(title="2026-27 Term 1 CSC5010 Artificial Intelligence")
    rows = [
        {
            "title": "Homework 1 (old)",
            "status_text": "Upcoming",
            "grade": "-",
            "points_possible": "/100",
            "due_text": "MAR 1, 2026",
            "row_class": "sortable_item_row upcoming_item_row",
        },
        {
            "title": "Project 4",
            "status_text": "Upcoming",
            "status_alt": "In Progress",
            "grade": "-",
            "points_possible": "/100",
            "due_text": "DE C 1, 2026",
            "row_class": "sortable_item_row upcoming_item_row",
        },
        {
            "title": "Project 1",
            "status_text": "Upcoming",
            "grade": "",
            "points_possible": "/100",
            "due_text": "Dec 26, 2026",
            "row_class": "sortable_item_row upcoming_item_row",
        },
        {
            "title": "Old Graded Work",
            "status_text": "Graded",
            "grade": "88",
            "points_possible": "/100",
            "due_text": "APR 1, 2026",
            "row_class": "sortable_item_row graded_item_row",
        },
        {
            "title": "Old Stale Row",
            "status_text": "Upcoming",
            "grade": "-",
            "points_possible": "/100",
            "due_text": "MAY 17, 2026",
            "row_class": "sortable_item_row upcoming_item_row",
        },
    ]

    default = parse_gradebook(rows, [], course)
    assert default.hidden_stale == 2
    assert [item.title for item in default.items] == [
        "Homework 1 (old)" if False else "Project 4",
        "Project 1",
        "Old Graded Work",
    ]
    assert all(item.stale is False for item in default.items)

    included = parse_gradebook(rows, [], course, include_stale=True)
    assert included.hidden_stale == 0
    assert [item.title for item in included.items] == [
        "Homework 1 (old)",
        "Project 4",
        "Project 1",
        "Old Graded Work",
        "Old Stale Row",
    ]
    assert [item.stale for item in included.items] == [True, False, False, False, True]
    assert [item.status for item in included.items][1] == "grading"


def test_stale_rule_does_not_hide_without_term_or_published_score() -> None:
    old_due = _item("Legacy", grade="", points="/100", published=False)
    legacy = GradeItem(
        course_id="_1",
        course_code="CSC5010",
        course_title="CSC5010",
        title="Legacy",
        status="upcoming",
        grade="-",
        points_possible="/100",
        due_text="MAR 1, 2026",
        published=False,
    )
    assert is_stale_upcoming(legacy, None) is False
    assert is_stale_upcoming(legacy, date(2026, 9, 1)) is True
    assert (
        is_stale_upcoming(
            GradeItem(
                course_id="_1",
                course_code="CSC5010",
                course_title="CSC5010",
                title="Old Published",
                status="upcoming",
                grade="-",
                due_text="MAR 1, 2026",
                published=True,
            ),
            date(2026, 9, 1),
        )
        is False
    )
    assert old_due.course_code == "CSC5010"


# ---------------------------------------------------------------- CLI 契约


def _sample_course_grades(*, with_weights: bool = False) -> CourseGrades:
    del with_weights
    return CourseGrades(
        course_id="_18482_1",
        course_code="CSC5010",
        course_title="CSC5010 Artificial Intelligence",
        items=[
            GradeItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Project 1",
                status="graded",
                grade="88",
                points_possible="/100",
                category="Assignment",
                due_text="Dec 26, 2026",
                published=True,
            ),
            GradeItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Homework 1",
                status="graded",
                grade="80",
                points_possible="/100",
                due_text="Dec 20, 2026",
                published=True,
            ),
            GradeItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Quiz 1",
                status="upcoming",
                grade="",
                points_possible="/10",
                due_text="Dec 1, 2026",
                published=False,
            ),
        ],
    )


def _sample_with_stale(include_stale: bool) -> CourseGrades:
    grades = _sample_course_grades()
    if include_stale:
        grades.items.append(
            GradeItem(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                title="Old Homework",
                status="upcoming",
                grade="-",
                points_possible="/100",
                due_text="MAR 1, 2026",
                published=False,
                stale=True,
            )
        )
        grades.hidden_stale = 0
    else:
        grades.hidden_stale = 1
    return grades


class _FakePageCtx:
    def __enter__(self) -> object:
        return object()

    def __exit__(self, *_exc: object) -> bool:
        return False


def _patch_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stale_mode: bool = False,
    result: CourseGrades | None = None,
) -> dict[str, object]:
    from bb_sync.core import service

    calls: dict[str, object] = {}

    def fake_open_page(_console: object, *, headed: bool = False, keep_open: bool = False):
        return _FakePageCtx()

    def fake_login(_page: object, _console: object, *, headed: bool = False) -> None:
        return None

    def fake_scrape_courses(_page: object, include: object, _console: object):
        return [_course()]

    def fake_grades(
        _page: object,
        _course_obj: Course,
        _console: object,
        *,
        include_stale: bool = False,
    ) -> CourseGrades:
        calls["include_stale"] = include_stale
        if result is not None:
            return result
        if stale_mode:
            return _sample_with_stale(include_stale)
        return _sample_course_grades()

    monkeypatch.setattr(service.launcher, "open_page", fake_open_page)
    monkeypatch.setattr(service, "ensure_login", fake_login)
    monkeypatch.setattr(service.scraper, "scrape_courses", fake_scrape_courses)
    monkeypatch.setattr(service.grades_scraper, "scrape_course_grades", fake_grades)
    return calls


def test_grades_json_contract_with_config_weights(cli, monkeypatch, config_file) -> None:
    _patch_service(monkeypatch)
    config_file.write_text(
        "root: ~/courses\nweights:\n  CSC5010:\n    Homework: 30\n    Assignment: 70\n",
        encoding="utf-8",
    )

    result = cli(["--json", "grades", "--course", "CSC5010"])

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["hidden_stale"] == 0
    course = payload["courses"][0]
    assert course["hidden_stale"] == 0
    assert course["weights_source"] == "config:CSC5010"
    weights = course["weights"]
    assert weights["source"] == "config:CSC5010"
    assert weights["status"] == "parsed"
    assert weights["detail"] == ""
    assert weights["total_weight"] == 100.0
    assert weights["categories"] == [
        {"name": "Homework", "weight": 30.0},
        {"name": "Assignment", "weight": 70.0},
    ]
    estimate = weights["estimate"]
    assert estimate["available"] is True
    assert estimate["graded_weight"] == 100.0
    assert estimate["earned_weight"] == 85.6
    assert estimate["current_score"] == 85.6
    assert estimate["unmatched_weight"] == 0.0
    assert estimate["ungraded_weight"] == 0.0
    assert estimate["unmapped_items"] == ["Quiz 1"]
    assert "非官方 Total" in estimate["note"]
    assert course["items"][0]["weight_category"] == "Assignment"
    assert course["items"][0]["weight_percent"] == 70.0
    assert course["items"][0]["weight"] == ""  # 页面原始字段语义不变
    assert course["items"][0]["stale"] is False


def test_grades_human_output_prints_source_table_and_estimate(
    cli, monkeypatch, config_file
) -> None:
    _patch_service(monkeypatch)
    config_file.write_text(
        "root: ~/courses\nweights:\n  CSC5010:\n    Homework: 30\n    Assignment: 70\n",
        encoding="utf-8",
    )

    result = cli(["grades", "--course", "CSC5010"])

    assert result.exit_code == 0, result.stderr
    assert "权重来源: config:CSC5010（手动配置）" in result.stdout
    assert "权重表: Homework 30%  |  Assignment 70%（合计 100%）" in result.stdout
    assert "按配置权重估算: 已评分权重 100%" in result.stdout
    assert "已获得 85.6/100" in result.stdout
    assert "当前折算 85.6（按配置权重估算，非官方 Total）" in result.stdout
    assert "配置权重 Assignment 70%" in result.stdout
    assert "未归因条目: Quiz 1" in result.stdout


def test_grades_without_config_weights_keeps_page_only_output(
    cli, monkeypatch, config_file
) -> None:
    _patch_service(monkeypatch)
    config_file.write_text("root: ~/courses\nweights: {}\n", encoding="utf-8")

    result = cli(["--json", "grades", "--course", "CSC5010"])

    assert result.exit_code == 0, result.stderr
    course = json.loads(result.stdout)["courses"][0]
    assert course["weights_source"] == ""
    assert course["weights"] is None
    assert all(item["weight_category"] == "" for item in course["items"])
    assert all(item["weight_percent"] is None for item in course["items"])

    human = cli(["grades", "--course", "CSC5010"])
    assert human.exit_code == 0, human.stderr
    assert "权重来源" not in human.stdout
    assert "按配置权重估算" not in human.stdout
    assert "Project 1" in human.stdout


def test_grades_weights_total_not_100_warns_but_succeeds(cli, monkeypatch, config_file) -> None:
    _patch_service(monkeypatch)
    config_file.write_text(
        "root: ~/courses\nweights:\n  CSC5010:\n    Homework: 40\n    Assignment: 40\n",
        encoding="utf-8",
    )

    result = cli(["--json", "grades", "--course", "CSC5010"])

    assert result.exit_code == 0, result.stderr
    assert "权重合计 80%" in result.stderr
    course = json.loads(result.stdout)["courses"][0]
    assert course["weights"]["status"] == "parsed"
    assert "一致性" not in course["weights"]["detail"]
    assert "合计 80%" in course["weights"]["detail"]
    assert course["weights"]["total_weight"] == 80.0

    human = cli(["grades", "--course", "CSC5010"])
    assert human.exit_code == 0, human.stderr
    assert "提示: 权重合计 80%" in human.stdout


def test_grades_stale_rows_hidden_by_default_and_shown_with_include_stale(cli, monkeypatch) -> None:
    calls = _patch_service(monkeypatch, stale_mode=True)

    default = cli(["--json", "grades", "--course", "CSC5010"])
    assert default.exit_code == 0, default.stderr
    assert calls["include_stale"] is False
    payload = json.loads(default.stdout)
    assert payload["hidden_stale"] == 1
    course = payload["courses"][0]
    assert course["hidden_stale"] == 1
    assert [item["title"] for item in course["items"]] == [
        "Project 1",
        "Homework 1",
        "Quiz 1",
    ]
    assert all("stale" not in item or item["stale"] is False for item in course["items"])

    human = cli(["grades", "--course", "CSC5010"])
    assert human.exit_code == 0, human.stderr
    assert "已隐藏 1 条旧学期遗留项，--include-stale 查看" in human.stdout

    included = cli(["--json", "grades", "--course", "CSC5010", "--include-stale"])
    assert included.exit_code == 0, included.stderr
    assert calls["include_stale"] is True
    payload = json.loads(included.stdout)
    assert payload["hidden_stale"] == 0
    course = payload["courses"][0]
    assert course["hidden_stale"] == 0
    assert course["items"][-1]["title"] == "Old Homework"
    assert course["items"][-1]["stale"] is True
    assert [item["stale"] for item in course["items"][:-1]] == [False, False, False]

    human_included = cli(["grades", "--course", "CSC5010", "--include-stale"])
    assert human_included.exit_code == 0, human_included.stderr
    assert "旧学期遗留" in human_included.stdout
    assert "已隐藏" not in human_included.stdout


def test_grades_no_stale_rows_json_has_zero_hidden_stale(cli, monkeypatch) -> None:
    _patch_service(monkeypatch)

    result = cli(["--json", "grades", "--course", "CSC5010"])

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["hidden_stale"] == 0
    assert payload["courses"][0]["hidden_stale"] == 0
    human = cli(["grades", "--course", "CSC5010"])
    assert "已隐藏" not in human.stdout


def test_grades_help_documents_weights_and_include_stale_without_source(cli) -> None:
    result = cli(["grades", "--help"])
    assert result.exit_code == 0
    assert "--source" not in result.stdout
    assert "weights" in result.stdout
    assert "--include-stale" in result.stdout
    assert "bb-sync grades --include-stale" in result.stdout
    assert "--include-retired" in result.stdout
    assert "--write" in result.stdout


# ---------------------------------------------------------------- Total 一致性核对


def _graded(title: str, grade: str, points: str) -> GradeItem:
    return GradeItem(
        course_id="_18482_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        title=title,
        status="graded",
        grade=grade,
        points_possible=points,
        published=True,
    )


def test_visible_graded_sum_skips_blank_and_stale_items() -> None:
    items = [
        _graded("A", "20.35", "/30"),
        _graded("B", "13", "/11"),
        GradeItem(
            course_id="_1",
            course_code="MDS5020",
            course_title="MDS5020",
            title="未公布",
            status="upcoming",
            grade="-",
            points_possible="/10",
            published=False,
        ),
        GradeItem(
            course_id="_1",
            course_code="MDS5020",
            course_title="MDS5020",
            title="旧学期",
            status="upcoming",
            grade="-",
            points_possible="/100",
            published=False,
            stale=True,
        ),
    ]
    assert visible_graded_sum(items) == (33.35, 41.0)
    assert visible_graded_sum([]) is None


def test_build_total_check_flags_mismatch_only_beyond_tolerance() -> None:
    items = [_graded("A", "20.35", "/30"), _graded("B", "13", "/11")]
    mismatched = CourseGrades(
        course_id="_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        items=items,
        total=GradeSummary(title="Total", grade="43.35", points_possible="/51"),
    )
    check = build_total_check(mismatched)
    assert check is not None and check.mismatch is True
    assert check.summary == "Total"
    assert check.page_grade == 43.35
    assert check.visible_grade == 33.35
    payload = check.as_dict()
    assert payload["visible_graded_sum"] == {"grade": 33.35, "points_possible": 41.0}
    assert payload["difference"] == {"grade": 10.0, "points_possible": 10.0}

    consistent = CourseGrades(
        course_id="_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        items=items,
        total=GradeSummary(title="Total", grade="33.35", points_possible="/41"),
    )
    assert build_total_check(consistent) is None

    within_tolerance = CourseGrades(
        course_id="_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        items=items,
        total=GradeSummary(
            title="Total",
            grade=str(33.35 + TOTAL_TOLERANCE / 2),
            points_possible="/41",
        ),
    )
    assert build_total_check(within_tolerance) is None


def test_build_total_check_skips_blank_total_and_falls_back_to_weighted() -> None:
    items = [_graded("A", "20", "/20")]
    blank_total = CourseGrades(
        course_id="_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        items=items,
        total=GradeSummary(title="Total", grade="-", points_possible="/20"),
    )
    assert build_total_check(blank_total) is None

    weighted = CourseGrades(
        course_id="_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        items=items,
        weighted_total=GradeSummary(title="Weighted Total", grade="10", points_possible="/20"),
    )
    fallback = build_total_check(weighted)
    assert fallback is not None and fallback.summary == "Weighted Total"


def test_stale_rows_hidden_do_not_trigger_total_mismatch() -> None:
    course = _course(title="2026-27 Term 1 CSC5010 Artificial Intelligence")
    rows = [
        {
            "title": "Homework 1",
            "status_text": "Graded",
            "grade": "20",
            "points_possible": "/20",
            "row_class": "sortable_item_row graded_item_row",
        },
        {
            "title": "Old Row",
            "status_text": "Upcoming",
            "grade": "-",
            "points_possible": "/30",
            "due_text": "MAR 1, 2026",
            "row_class": "sortable_item_row upcoming_item_row",
        },
    ]
    totals = [{"title": "Total", "grade": "20", "points_possible": "/20"}]

    default = parse_gradebook(rows, totals, course)
    assert default.hidden_stale == 1
    assert default.total_check is None
    assert default.total_mismatch is False

    included = parse_gradebook(rows, totals, course, include_stale=True)
    assert included.hidden_stale == 0
    # 被显式包含的旧学期行带 stale=True，不参与合计，仍不应触发提示。
    assert included.total_check is None


def test_grades_json_reports_total_mismatch(cli, monkeypatch, config_file) -> None:
    config_file.write_text("root: ~/courses\nweights: {}\n", encoding="utf-8")
    grades = CourseGrades(
        course_id="_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        items=[_graded("A", "20.35", "/30"), _graded("B", "13", "/11")],
        total=GradeSummary(title="Total", grade="43.35", points_possible="/51"),
    )
    grades.total_check = build_total_check(grades)
    _patch_service(monkeypatch, result=grades)

    result = cli(["--json", "grades", "--course", "CSC5010"])

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["total_mismatch"] is True
    course = payload["courses"][0]
    assert course["total_mismatch"] is True
    assert course["total"]["grade"] == "43.35"  # 页面原值不变
    check = course["total_check"]
    assert check["mismatch"] is True
    assert check["summary"] == "Total"
    assert check["page"] == {"grade": 43.35, "points_possible": 51.0}
    assert check["visible_graded_sum"] == {"grade": 33.35, "points_possible": 41.0}

    human = cli(["grades", "--course", "CSC5010"])
    assert human.exit_code == 0, human.stderr
    assert "页面 Total 43.35/51 与可见已评分项合计 33.35/41 不一致" in human.stdout
    assert "总评一律以页面原值为准" in human.stdout
    assert "总评: Total: 43.35/51" in human.stdout


def test_grades_consistent_or_blank_total_has_no_mismatch(cli, monkeypatch, config_file) -> None:
    config_file.write_text("root: ~/courses\nweights: {}\n", encoding="utf-8")
    consistent = CourseGrades(
        course_id="_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        items=[_graded("A", "20", "/20")],
        total=GradeSummary(title="Total", grade="20", points_possible="/20"),
    )
    consistent.total_check = build_total_check(consistent)
    _patch_service(monkeypatch, result=consistent)

    result = cli(["--json", "grades", "--course", "CSC5010"])
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["total_mismatch"] is False
    assert payload["courses"][0]["total_mismatch"] is False
    assert payload["courses"][0]["total_check"] is None

    human = cli(["grades", "--course", "CSC5010"])
    assert human.exit_code == 0, human.stderr
    assert "不一致" not in human.stdout

    blank = CourseGrades(
        course_id="_1",
        course_code="MDS5020",
        course_title="MDS5020 Data Science",
        items=[_graded("A", "20", "/20")],
        total=GradeSummary(title="Total", grade="-", points_possible="/20"),
    )
    blank.total_check = build_total_check(blank)
    _patch_service(monkeypatch, result=blank)

    blank_json = cli(["--json", "grades", "--course", "CSC5010"])
    assert blank_json.exit_code == 0, blank_json.stderr
    assert json.loads(blank_json.stdout)["total_mismatch"] is False
    blank_human = cli(["grades", "--course", "CSC5010"])
    assert "不一致" not in blank_human.stdout
