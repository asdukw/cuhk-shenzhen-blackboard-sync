"""``bb-sync cte`` —— 一键完成 OCTE 课程评教。"""

from __future__ import annotations

import typer

from bb_sync.context import Context
from bb_sync.core.errors import BbSyncError, UsageError
from bb_sync.octe import service
from bb_sync.octe.survey import VALID_SATISFACTION, SurveyProfile

HELP = """一键完成 OCTE（课程与教学评估）里所有待评教问卷。

登录态复用 bb-sync 自己的浏览器 profile（OCTE 与 Blackboard 共用 ADFS SSO）。
默认把所有满意度题（q1-q18）都选最高档，背景题使用内置默认值，
然后逐门提交；提交前可用 --dry-run 预览每门课的作答。

示例：
  bb-sync cte --dry-run                 只预览，不提交
  bb-sync --json cte --dry-run          以 JSON 输出预览结果
  bb-sync cte                           提交全部待评教课程
  bb-sync cte --course MDS5122          只提交指定课程（可重复）
  bb-sync cte --satisfaction 5          满意度题选 5 分而不是 6 分
  bb-sync cte --headed --keep-open      有头模式，保留浏览器便于排查
"""

app = typer.Typer(help=HELP.splitlines()[0], add_completion=False)


def _profile_from_options(**overrides: str | None) -> SurveyProfile:
    """按 CLI 背景选项构建 :class:`SurveyProfile`，非法参数转成退出码 2。"""
    values = {key: value for key, value in overrides.items() if value is not None}
    try:
        return SurveyProfile(**values)
    except (ValueError, TypeError) as exc:
        raise UsageError(
            f"评教背景信息不合法：{exc}",
            "请检查 --school / --level / --year / --course-type / --gender / "
            "--language / --attendance / --hours / --grade 等参数取值；"
            "可运行 bb-sync cte --help 查看示例",
        ) from exc


def _validate_satisfaction(satisfaction: str) -> str:
    """校验满意度分值（1-6）。"""
    value = satisfaction.strip()
    if value not in VALID_SATISFACTION:
        raise UsageError(
            f"满意度参数不合法：{satisfaction!r}",
            "请为 --satisfaction 指定 1 到 6 的整数（默认 6 表示非常满意）",
        )
    return value


@app.command("cte")
def cte(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="只预览作答，不提交"),
    course: list[str] = typer.Option(
        None, "--course", help="只处理指定课程代码（可多次），如 --course MDS5122"
    ),
    satisfaction: str = typer.Option("6", "--satisfaction", help="满意度题取值（1-6，默认 6）"),
    school: str = typer.Option(None, "--school", help="背景题 a：学院，如 SDS"),
    level: str = typer.Option(None, "--level", help="背景题 b：Undergraduate / Postgraduate"),
    year: str = typer.Option(None, "--year", help="背景题 c：Year 1 / Year 2 ..."),
    course_type: str = typer.Option(None, "--course-type", help="背景题 d：如 Major Required"),
    gender: str = typer.Option(None, "--gender", help="背景题 e：Female / Male"),
    language: str = typer.Option(None, "--language", help="背景题 f：English / Putonghua"),
    attendance: str = typer.Option(None, "--attendance", help="上课语言使用比例，如 91-100%"),
    hours_per_week: str = typer.Option(None, "--hours", help="每周课外投入，如 8-11"),
    expected_grade: str = typer.Option(None, "--grade", help="预期成绩，如 A"),
    comment: str = typer.Option("", "--comment", help="开放题评语（默认留空）"),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """提交 OCTE 待评教问卷。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    profile = _profile_from_options(
        school=school,
        level=level,
        year=year,
        course_type=course_type,
        gender=gender,
        language=language,
        attendance=attendance,
        hours_per_week=hours_per_week,
        expected_grade=expected_grade,
        comment=comment,
    )
    validated_satisfaction = _validate_satisfaction(satisfaction)

    options = service.CteOptions(
        profile=profile,
        console=console,
        satisfaction=validated_satisfaction,
        courses=course or None,
        dry_run=dry_run,
        headed=headed,
        keep_open=keep_open,
    )
    result = service.run_cte(options)
    console.emit(result.as_dict())
    if result.failed:
        raise BbSyncError(
            f"{result.failed} 门课评教失败",
            "可加 --headed --keep-open 排查具体课程后重试",
        )


__all__ = ["HELP", "app", "cte"]
