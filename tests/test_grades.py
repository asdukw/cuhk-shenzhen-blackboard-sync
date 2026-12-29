"""``bb-sync grades`` 的离线测试：成绩解析、抓取边界与 CLI 契约。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from bb_sync.blackboard import grades as grades_scraper
from bb_sync.blackboard.grades_parsing import (
    field_text,
    parse_gradebook,
    parse_published_flag,
    score_text,
    summary_kind,
)
from bb_sync.blackboard.models import (
    Course,
    CourseGrades,
    GradeItem,
    GradesStats,
    GradeSummary,
    StatusStats,
)
from bb_sync.core.errors import AuthError


def _fake_target_closed(message: str = "page closed") -> Exception:
    cls = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )
    return cls(message)


def _course() -> Course:
    return Course(bb_id="_18482_1", title="CSC5010 Artificial Intelligence")


def _sample_course_grades() -> CourseGrades:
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
                weight="20%",
                category="Assignment",
                due_text="Dec 26, 2026",
                last_activity="Dec 6, 2026 8:34 PM",
                published=True,
                feedback="Good work",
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
        total=GradeSummary(title="Total", grade="88", points_possible="/100"),
        weighted_total=GradeSummary(
            title="Weighted Total", grade="90", points_possible="/100", weight="20%"
        ),
    )


class _FakePageCtx:
    def __enter__(self) -> object:
        return object()

    def __exit__(self, *_exc: object) -> bool:
        return False


def _patch_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    result: CourseGrades | None = None,
    error: Exception | None = None,
    courses: list[Course] | None = None,
) -> dict[str, object]:
    """把 ``service.collect_grades`` 的浏览器 / 登录 / 抓取边界换成离线假实现。"""
    from bb_sync.core import service

    calls: dict[str, object] = {}
    course_list = courses if courses is not None else [_course()]

    def fake_open_page(_console: object, *, headed: bool = False, keep_open: bool = False):
        calls["open"] = (headed, keep_open)
        return _FakePageCtx()

    def fake_login(_page: object, _console: object, *, headed: bool = False) -> None:
        calls["login_headed"] = headed

    def fake_scrape_courses(_page: object, include: object, _console: object) -> list[Course]:
        calls["include"] = include
        return list(course_list)

    def fake_grades(
        _page: object,
        course: Course,
        _console: object,
        *,
        include_stale: bool = False,
    ) -> CourseGrades:
        calls["include_stale"] = include_stale
        requested = calls.setdefault("requested", [])
        assert isinstance(requested, list)
        requested.append(course.code)
        if error is not None:
            raise error
        return result if result is not None else _sample_course_grades()

    monkeypatch.setattr(service.launcher, "open_page", fake_open_page)
    monkeypatch.setattr(service, "ensure_login", fake_login)
    monkeypatch.setattr(service.scraper, "scrape_courses", fake_scrape_courses)
    monkeypatch.setattr(service.grades_scraper, "scrape_course_grades", fake_grades)
    return calls


# ---------------------------------------------------------------- 纯解析


def test_summary_kind_prefers_weighted_and_recognizes_aliases() -> None:
    assert summary_kind("Weighted Total") == "weighted"
    assert summary_kind("加权总评") == "weighted"
    assert summary_kind("Total") == "total"
    assert summary_kind("总评") == "total"
    assert summary_kind("Course Total") == "total"
    assert summary_kind("Project 1") == ""
    assert summary_kind("Total Quality Management") == ""
    assert summary_kind("Weighted Graphs") == ""


def test_parse_gradebook_extracts_items_totals_and_optional_fields() -> None:
    rows = [
        {
            "title": "Project 1",
            "due_text": "Due: Dec 26, 2026",
            "last_activity": "Dec 6, 2026 8:34 PM",
            "status_text": "Graded",
            "status_alt": "",
            "grade": "88",
            "points_possible": "/100",
            "weight": "Weight: 20%",
            "category": "Category: Assignment",
            "feedback": "Nice work",
            "published": "",
            "row_class": "sortable_item_row graded_item_row row expanded",
        },
        {
            "title": "Quiz 1",
            "due_text": "截止: Dec 1, 2026",
            "status_text": "Upcoming",
            "status_alt": "",
            "grade": "-",
            "points_possible": "/10",
            "weight": "",
            "category": "",
            "published": "",
            "row_class": "sortable_item_row upcoming_item_row row expanded",
        },
        {"title": "Total", "grade": "88", "points_possible": "/100"},
        {"title": "Weighted Total", "grade": "90", "points_possible": "/100", "weight": "20%"},
    ]
    result = parse_gradebook(rows, [], _course())

    assert len(result.items) == 2
    project = result.items[0]
    assert project.course_code == "CSC5010"
    assert project.title == "Project 1"
    assert project.status == "graded"
    assert project.grade == "88"
    assert project.points_possible == "/100"
    assert project.weight == "20%"
    assert project.category == "Assignment"
    assert project.due_text == "Dec 26, 2026"
    assert project.last_activity == "Dec 6, 2026 8:34 PM"
    assert project.feedback == "Nice work"
    assert project.published is True

    quiz = result.items[1]
    assert quiz.status == "upcoming"
    assert quiz.grade == "-"
    assert quiz.published is False
    assert quiz.due_text == "Dec 1, 2026"

    assert result.total is not None and result.total.title == "Total"
    assert result.total.grade == "88"
    assert result.weighted_total is not None
    assert result.weighted_total.title == "Weighted Total"
    assert result.weighted_total.grade == "90"
    assert result.weighted_total.weight == "20%"


def test_parse_gradebook_merges_standalone_total_elements() -> None:
    rows = [{"title": "Homework 1", "grade": "", "points_possible": "/50"}]
    totals = [
        {"title": "finalGrade", "grade": "82", "points_possible": "/100"},
        {"title": "weightedTotal", "grade": "85", "points_possible": "/100"},
    ]
    result = parse_gradebook(rows, totals, _course())

    assert result.items[0].published is False
    assert result.total is not None and result.total.title == "Total"
    assert result.total.grade == "82"
    assert result.weighted_total is not None
    assert result.weighted_total.title == "Weighted Total"
    assert result.weighted_total.grade == "85"


def test_parse_gradebook_handles_missing_items_and_totals() -> None:
    result = parse_gradebook([], [], _course())
    assert result.items == []
    assert result.total is None
    assert result.weighted_total is None


def test_published_flag_explicit_overrides_grade_inference() -> None:
    rows = [
        {
            "title": "Hidden Score",
            "status_text": "Graded",
            "grade": "95",
            "points_possible": "/100",
            "published": "false",
        },
        {
            "title": "Shown Without Score",
            "status_text": "Graded",
            "grade": "",
            "published": "true",
        },
    ]
    result = parse_gradebook(rows, [], _course())
    assert result.items[0].published is False
    assert result.items[1].published is True
    assert parse_published_flag("1") is True
    assert parse_published_flag("未公布") is False
    assert parse_published_flag("maybe") is None


def test_score_text_and_field_text_placeholders() -> None:
    assert score_text("85", "/100") == "85/100"
    assert score_text("85", "100") == "85/100"
    assert score_text("", "/100", published=False) == "未公布"
    assert score_text("", "", published=False) == "未公布"
    assert score_text("-", "/100", published=True) == "-"
    assert field_text("") == "-"
    assert field_text("  20%  ") == "20%"


def test_build_grades_markdown_contains_totals_items_and_feedback() -> None:
    from bb_sync.core.grades import build_grades_markdown

    markdown = build_grades_markdown(
        _sample_course_grades(), generated_at=datetime(2026, 10, 14, 21, 3)
    )
    assert "# CSC5010 成绩" in markdown
    assert "更新时间：2026-10-14 21:03" in markdown
    assert "- **Total**：88/100" in markdown
    assert "- **Weighted Total**：90/100（权重 20%）" in markdown
    assert "| 名称 | 得分 | 满分 | 权重 | 类别 | 截止 | 状态 | 公布 |" in markdown
    assert "Project 1" in markdown
    assert "未公布" in markdown
    assert "## 教师反馈" in markdown
    assert "Good work" in markdown


# ---------------------------------------------------------------- 浏览器抓取边界


class _GradesPage:
    def __init__(
        self,
        *,
        rows: list[dict[str, object]] | None = None,
        totals: list[dict[str, object]] | None = None,
        evaluate_error: Exception | None = None,
        redirect_url: str | None = None,
    ) -> None:
        self.url = "https://bb.cuhk.edu.cn/webapps/gradebook/do/student/viewGrades"
        self.rows = rows or []
        self.totals = totals or []
        self.evaluate_error = evaluate_error
        self.redirect_url = redirect_url

    def goto(self, url: str, **kwargs: object) -> object:
        self.url = self.redirect_url or url

        class _Resp:
            status = 200

        return _Resp()

    def wait_for_selector(self, *args: object, **kwargs: object) -> None:
        return None

    def evaluate(self, script: str) -> object:
        if script == grades_scraper.gradebook.GRADES_VIEW:
            return {"rows": self.rows, "totals": self.totals, "partial": False}
        if self.evaluate_error is not None:
            raise self.evaluate_error
        return None

    def wait_for_timeout(self, *args: object, **kwargs: object) -> None:
        return None


def test_scrape_course_grades_reads_rows_and_totals() -> None:
    from bb_sync.core.output import Console

    page = _GradesPage(
        rows=[
            {
                "title": "Homework 1",
                "status_text": "Graded",
                "grade": "95",
                "points_possible": "/100",
            },
            {"title": "Total", "grade": "95", "points_possible": "/100"},
        ],
        totals=[{"title": "weightedTotal", "grade": "96", "points_possible": "/100"}],
    )
    result = grades_scraper.scrape_course_grades(page, _course(), Console(quiet=True))  # type: ignore[arg-type]

    assert [item.title for item in result.items] == ["Homework 1"]
    assert result.items[0].grade == "95"
    assert result.total is not None and result.total.grade == "95"
    assert result.weighted_total is not None and result.weighted_total.grade == "96"


def test_scrape_course_grades_propagates_target_closed_from_evaluate() -> None:
    from bb_sync.core.output import Console

    error = _fake_target_closed()
    page = _GradesPage(evaluate_error=error)
    with pytest.raises(Exception) as excinfo:
        grades_scraper.scrape_course_grades(page, _course(), Console(quiet=True))  # type: ignore[arg-type]
    assert excinfo.value is error

    # 普通异常仍被忽略，不影响后续表格读取。
    result = grades_scraper.scrape_course_grades(
        _GradesPage(evaluate_error=RuntimeError("filter failed")),  # type: ignore[arg-type]
        _course(),
        Console(quiet=True),
    )
    assert result.items == []


def test_scrape_course_grades_redirect_to_login_raises_auth_error() -> None:
    from bb_sync.core.output import Console

    page = _GradesPage(redirect_url="https://sts.cuhk.edu.cn/adfs/ls/?SAMLRequest=abc")
    with pytest.raises(AuthError) as excinfo:
        grades_scraper.scrape_course_grades(page, _course(), Console(quiet=True))  # type: ignore[arg-type]
    assert excinfo.value.exit_code == 3
    assert excinfo.value.hint


# ---------------------------------------------------------------- CLI 契约


def test_grades_json_contract(cli, monkeypatch) -> None:
    calls = _patch_service(monkeypatch, courses=[_course(), Course("_2_1", "CEC5000: Essay")])

    result = cli(["--json", "grades", "--course", "CSC5010"])

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert calls["include"] == "all"
    assert calls["requested"] == ["CSC5010"]
    assert payload["failed"] == 0
    assert payload["total"] == 2
    course = payload["courses"][0]
    assert course["course_id"] == "_18482_1"
    assert course["course_code"] == "CSC5010"
    assert course["path"] == ""
    assert course["total"] == {
        "title": "Total",
        "grade": "88",
        "points_possible": "/100",
        "weight": "",
    }
    assert course["weighted_total"]["title"] == "Weighted Total"
    project = course["items"][0]
    assert project["title"] == "Project 1"
    assert project["grade"] == "88"
    assert project["points_possible"] == "/100"
    assert project["weight"] == "20%"
    assert project["category"] == "Assignment"
    assert project["published"] is True
    assert project["feedback"] == "Good work"
    quiz = course["items"][1]
    assert quiz["grade"] == ""
    assert quiz["published"] is False


def test_grades_human_output_uses_placeholders_and_totals(cli, monkeypatch) -> None:
    _patch_service(monkeypatch)

    result = cli(["grades", "--course", "CSC5010"])

    assert result.exit_code == 0, result.stderr
    assert "CSC5010 Artificial Intelligence" in result.stdout
    assert "总评: Total: 88/100  |  Weighted Total: 90/100（权重 20%）" in result.stdout
    assert "Project 1" in result.stdout
    assert "得分 88" in result.stdout
    assert "满分 /100" in result.stdout
    assert "权重 20%" in result.stdout
    assert "类别 Assignment" in result.stdout
    assert "截止 Dec 26, 2026" in result.stdout
    assert "已公布" in result.stdout
    assert "Quiz 1" in result.stdout
    assert "得分 未公布" in result.stdout
    assert "未公布" in result.stdout


def test_grades_forwards_headed_keep_open_and_write(
    cli, monkeypatch, config_file, tmp_path
) -> None:
    calls = _patch_service(monkeypatch)
    config_file.write_text(
        f"root: {(tmp_path / 'courses').as_posix()}\ncourse_dirs:\n  CSC5010: Custom_AI\n",
        encoding="utf-8",
    )

    result = cli(
        [
            "grades",
            "--course",
            "CSC5010",
            "--headed",
            "--keep-open",
            "--write",
        ]
    )

    assert result.exit_code == 0, result.stderr
    assert calls["open"] == (True, True)
    assert calls["login_headed"] is True


def test_grades_write_only_creates_grades_md_and_is_overwrite(
    cli, monkeypatch, config_file, tmp_path
) -> None:
    _patch_service(monkeypatch)
    courses_root = tmp_path / "courses"
    config_file.write_text(
        f"root: {courses_root.as_posix()}\ncourse_dirs:\n  CSC5010: Custom_AI\n",
        encoding="utf-8",
    )
    course_dir = courses_root / "Custom_AI"
    course_dir.mkdir(parents=True)
    announcements = course_dir / "announcements.md"

    default = cli(["grades", "--course", "CSC5010"])
    assert default.exit_code == 0, default.stderr
    assert not (course_dir / "grades.md").exists()

    stale = course_dir / "grades.md"
    # 用同课已写入的旧报告验证更新。无归属的旧文件不得仅按目录名覆盖。
    first = cli(["--json", "grades", "--course", "CSC5010", "--write"])
    assert first.exit_code == 0 and _course().bb_id in stale.read_text(encoding="utf-8")
    announcements.write_text("keep me", encoding="utf-8")
    with stale.open("a", encoding="utf-8") as stream:
        stream.write("stale content")
    wrote = cli(["--json", "grades", "--course", "CSC5010", "--write"])

    assert wrote.exit_code == 0, wrote.stderr
    payload = json.loads(wrote.stdout)
    target = course_dir / "grades.md"
    assert Path(str(payload["courses"][0]["path"])) == target
    content = target.read_text(encoding="utf-8")
    assert "stale content" not in content
    assert "Project 1" in content
    assert "未公布" in content
    assert "Total" in content
    assert "Weighted Total" in content
    assert announcements.read_text(encoding="utf-8") == "keep me"
    assert sorted(path.name for path in course_dir.iterdir()) == [
        "announcements.md",
        "grades.md",
    ]


def test_grades_default_skips_retired_and_include_retired_restores(
    cli, monkeypatch, config_file
) -> None:
    _patch_service(monkeypatch)
    config_file.write_text("retired:\n  - CSC5010\n", encoding="utf-8")

    blocked = cli(["--json", "grades"])
    assert blocked.exit_code == 6
    assert blocked.stdout == ""
    assert "退役" in blocked.stderr

    included = cli(["--json", "grades", "--include-retired"])
    assert included.exit_code == 0, included.stderr
    payload = json.loads(included.stdout)
    assert payload["courses"][0]["course_code"] == "CSC5010"


def test_grades_auth_error_exits_three_with_hint(cli, monkeypatch) -> None:
    _patch_service(
        monkeypatch,
        error=AuthError(
            "读取成绩时被退回登录页",
            "登录态已失效；重跑一次让 bb-sync 重新登录（必要时加 --headed）",
        ),
    )

    result = cli(["--json", "grades", "--course", "CSC5010"])

    assert result.exit_code == 3
    assert result.stdout == ""
    assert "读取成绩时被退回登录页" in result.stderr
    assert "→ 登录态已失效" in result.stderr


def test_grades_target_closed_exits_seven(cli, monkeypatch) -> None:
    _patch_service(monkeypatch, error=_fake_target_closed())

    result = cli(["grades", "--course", "CSC5010"])

    assert result.exit_code == 7
    assert result.stdout == ""
    assert "浏览器在命令执行途中被关闭" in result.stderr
    assert "未预期的错误" not in result.stderr
    assert "Traceback" not in result.stderr


def test_grades_help_and_examples(cli) -> None:
    result = cli(["grades", "--help"])
    assert result.exit_code == 0
    assert "示例：" in result.stdout
    assert "bb-sync --json grades --course CSC5010" in result.stdout
    assert "--write" in result.stdout
    assert "--include-retired" in result.stdout


def test_grades_help_does_not_import_playwright(tmp_path: Path) -> None:
    """新进程验证 ``grades --help`` 不导入 playwright / pydantic / rich / keyring。"""
    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import contextlib, io, sys\n"
        "from bb_sync.cli import main\n"
        "sys.argv = ['bb-sync', 'grades', '--help']\n"
        "buf = io.StringIO()\n"
        "with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):\n"
        "    try:\n"
        "        main()\n"
        "    except SystemExit as exc:\n"
        "        if exc.code not in (0, None):\n"
        "            raise\n"
        "bad = sorted(\n"
        "    {m.split('.')[0] for m in sys.modules}\n"
        "    & {'playwright', 'pydantic', 'rich', 'keyring'}\n"
        ")\n"
        "print(','.join(bad))\n"
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src) + (os.pathsep + existing if existing else "")
    env["BB_SYNC_HOME"] = str(tmp_path / ".bb-sync")
    env["BB_SYNC_NO_UPDATE_CHECK"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_grades_status_stats_models_remain_serializable() -> None:
    stats = GradesStats(
        courses=[
            CourseGrades(
                course_id="_18482_1",
                course_code="CSC5010",
                course_title="CSC5010 Artificial Intelligence",
                total=GradeSummary(title="Total", grade="88", points_possible="/100"),
            )
        ]
    )
    assert stats.total == 0
    payload = json.loads(json.dumps(stats.as_dict()))
    assert payload["courses"][0]["total"]["grade"] == "88"
    # ``status`` 的汇总结构保持原样，不被成绩模型污染。
    assert StatusStats().as_dict() == {"courses": [], "failed": 0, "total": 0, "items": []}


@pytest.mark.parametrize(
    "change", ["lost-row", "lost-total", "lost-grade", "late-redirect", "recover"]
)
def test_grade_snapshots_guard_previous_observations(change: str) -> None:
    from bb_sync.core.errors import NetworkError
    from bb_sync.core.output import Console

    class _ChangingPage(_GradesPage):
        reads = 0

        def evaluate(self, script: str) -> object:
            if script != grades_scraper.gradebook.GRADES_VIEW:
                return super().evaluate(script)
            self.reads += 1
            first = self.reads == 1
            if change == "late-redirect" and self.reads == 3:
                self.url = self.url.replace("_18482_1", "_2_1")
            rows = [{"title": "Lab", "grade": "82"}]
            totals = [{"title": "Total", "grade": "82"}]
            if not first:
                if change == "lost-row":
                    rows = []
                elif change == "lost-total":
                    totals = []
                elif change == "lost-grade":
                    rows[0]["grade"] = ""
                elif change == "recover":
                    rows[0]["grade"] = "84"
                    totals[0]["grade"] = "84"
            return {"rows": rows, "totals": totals, "partial": first}

    page = _ChangingPage()
    if change == "recover":
        result = grades_scraper.scrape_course_grades(page, _course(), Console(quiet=True))  # type: ignore[arg-type]
        assert result.total and result.total.grade == result.items[0].grade == "84"
        assert page.reads == 4
    else:
        with pytest.raises(NetworkError):
            grades_scraper.scrape_course_grades(page, _course(), Console(quiet=True))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "reduced"),
    [
        ("grade", "-"),
        ("due_text", "Due: 03/01/26 23:59"),
        ("due_text", "Due: 03/01/26"),
        ("due_text", "Due: None"),
    ],
)
def test_grades_write_rejects_reduced_fields(
    cli, courses, monkeypatch: pytest.MonkeyPatch, field: str, reduced: str
) -> None:
    """首帧已读到真实得分和秒级截止，后续稳定的残缺帧也不能覆盖旧成绩。"""
    from contextlib import nullcontext

    from bb_sync.core import service
    from conftest import file_snapshot

    courses[:] = [Course("_1_1", "2026-27 Term 1 TST1001")]
    row: dict[str, object] = {
        "title": "Lab",
        "status_text": "Upcoming",
        "published": "false",
        "grade": "87",
        "due_text": "Due: 03/01/26 23:59:58",
    }
    page = _GradesPage(rows=[row])
    monkeypatch.setattr(service.launcher, "open_page", lambda *a, **kw: nullcontext(page))
    args = ["--json", "grades", "--write"]
    first = cli(args)
    assert first.exit_code == 0, first.stderr
    path = Path(first.json()["courses"][0]["path"])
    before = file_snapshot(path)
    assert b"87" in before[0] and b"23:59:58" in before[0]

    evaluate = page.evaluate

    def redraw(script: str) -> object:
        frame = evaluate(script)
        if script == grades_scraper.gradebook.GRADES_VIEW:
            page.rows = [{**row, field: reduced}]
        return frame

    monkeypatch.setattr(page, "evaluate", redraw)
    result = cli(args)
    assert file_snapshot(path) == before
    assert result.exit_code == 5 and "读取成绩失败" in result.stderr


@pytest.mark.parametrize("label", ["Due Date:", "截止日期：", "到期日 "])
def test_uncertain_dates_cannot_hide_a_current_grade(label: str) -> None:
    course = Course("_1_1", "2026-27 Term 1 TST1001")
    dates = "03/01/26 - 12/21/26"
    result = parse_gradebook(
        [{"title": "Quiz", "due_text": label + dates, "status_text": "Upcoming"}], course=course
    )
    assert result.hidden_stale == 0 and result.items[0].due_text == dates
