"""``bb-sync cte`` —— 一键完成 OCTE 课程评教。"""

from __future__ import annotations

import json
from typing import Any

import typer
from playwright.sync_api import sync_playwright

from bb_sync.browser.launcher import browser_session, connect
from bb_sync.context import Context
from bb_sync.core.errors import BbSyncError
from bb_sync.core.output import Console
from bb_sync.octe.client import CteClient
from bb_sync.octe.survey import BACKGROUND_FIELDS, SurveyProfile, build_answer, build_payload

SUBCOMMAND = "cte"
HELP = """一键完成 OCTE（课程与教学评估）里所有待评教问卷。

登录态复用 bb-sync 自己的浏览器 profile（OCTE 与 Blackboard 共用 ADFS SSO）。
默认把所有满意度题（q1-q18）都选最高档，背景题使用内置默认值，
然后逐门提交；提交前可用 --dry-run 预览每门课的作答。

示例：
  bb-sync cte --dry-run                 只预览，不提交
  bb-sync cte                           提交全部待评教课程
  bb-sync cte --course MDS5122          只提交指定课程（可重复）
  bb-sync cte --satisfaction 5          满意度题选 5 分而不是 6 分
  bb-sync cte --headed --keep-open      有头模式，保留浏览器便于排查
"""

app = typer.Typer(help=HELP.splitlines()[0], add_completion=False)


def _profile_from_options(**overrides: str) -> SurveyProfile:
    values = {key: value for key, value in overrides.items() if value is not None}
    try:
        return SurveyProfile(**values)
    except ValueError as exc:
        raise BbSyncError(f"评教背景信息不合法：{exc}") from exc


def _label(item: dict[str, Any]) -> str:
    return (
        f"{item.get('subjectNo')}-{item.get('section')} "
        f"{item.get('subjectName')}（{item.get('teachers')}）"
    )


def _warn_background(
    console: Console, profile: SurveyProfile, answers: dict[str, Any], course: str
) -> None:
    """只提示问卷实际用到的背景字段，正式提交时不列出个人取值。"""
    defaults: set[str] = set()
    unmatched: set[str] = set()
    for name, field in BACKGROUND_FIELDS.items():
        if name not in answers:
            continue
        option = {"hours_per_week": "hours", "expected_grade": "grade"}.get(field, field)
        flag = "--" + option.replace("_", "-")
        if answers[name] != profile.for_question(name):
            unmatched.add(flag)
        elif field not in profile.model_fields_set:
            defaults.add(flag)
    notices: list[str] = []
    if defaults:
        notices.append("使用默认值 " + "、".join(sorted(defaults)))
    if unmatched:
        notices.append("未匹配问卷选项，沿用首项或留空 " + "、".join(sorted(unmatched)))
    if notices:
        console.warn(f"[cte] {course} 背景题{'，'.join(notices)}。可用 --dry-run 预览作答。")


def _answer_course(
    client: CteClient,
    item: dict[str, Any],
    profile: SurveyProfile,
    console: Console,
    *,
    satisfaction: str,
    dry_run: bool,
) -> None:
    config = client.config_content(item["configId"])
    questions = json.loads(config["jsonContent"])
    answers = build_answer(questions, profile, satisfaction=satisfaction)

    # 前端会用 SIS 里的教师名单覆盖问卷配置里的 teachers（配置里是账号名）
    rows = client.instructors(item["id"], item["configId"])
    if rows:
        config = dict(config)
        config["teachers"] = ",".join(
            row.get("instrNameZhs") or row.get("instrNameEng") or "" for row in rows
        ).strip(",")

    teacher_info = None
    if any(q.get("type") == "composite_list" for q in questions):
        teacher_info = {"data": [{**row, "comments": row.get("comments") or ""} for row in rows]}
        answers.pop("teacherInfo", None)

    payload = build_payload(item, config, answers, teacher_info=teacher_info)
    if dry_run:
        console.log(f"[预览] {_label(item)}")
        for key in sorted(answers):
            console.log(f"  {key} = {answers[key]!r}")
        return

    _warn_background(console, profile, answers, item.get("subjectNo", "?"))
    client.submit(payload)
    console.success(f"[cte] 已提交：{_label(item)}")


def _report_incomplete(
    console: Console, targets: list[dict[str, Any]], results: list[dict[str, str]], *, dry_run: bool
) -> None:
    """失败或中途断线时保留已处理的班次。未收到回执的提交需要到站点核对。"""
    completed: list[str] = []
    pending: list[str] = []
    for index, item in enumerate(targets):
        done = index < len(results) and results[index]["status"] != "failed"
        label = f"{item.get('subjectNo', '?')}-{item.get('section', '?')}"
        if done:
            completed.append(label)
        else:
            pending.append(label)
    if not pending:
        return
    action = "已预览" if dry_run else "已提交"
    console.warn(f"[cte] {action} {len(completed)} 门（{'、'.join(completed) or '无'}）")
    console.warn(f"[cte] 待核对 {len(pending)} 门（{'、'.join(pending)}）")
    if not dry_run:
        console.hint("先用 bb-sync cte --dry-run 核对仍待评教的课程，避免重复提交")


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

    wanted = {code.upper() for code in (course or [])}
    results: list[dict[str, str]] = []

    with (
        browser_session(console, headed=headed, keep_open=keep_open) as session,
        sync_playwright() as p,
        connect(p, session) as (_browser, _context, page),
    ):
        client = CteClient(page, console)
        client.open()

        pending = client.list_pending()
        targets = [item for item in pending if not wanted or item["subjectNo"].upper() in wanted]
        try:
            for item in targets:
                label = _label(item)
                try:
                    _answer_course(
                        client, item, profile, console, satisfaction=satisfaction, dry_run=dry_run
                    )
                    status = "preview" if dry_run else "submitted"
                except BbSyncError as exc:
                    console.warn(f"[cte] 失败：{label} —— {exc}")
                    status = "failed"
                results.append({"course": label, "status": status})
        finally:
            _report_incomplete(console, targets, results, dry_run=dry_run)

    if not targets:
        console.log("[cte] 没有待评教的课程")
        console.emit({"pending": 0, "submitted": 0, "failed": 0, "items": []})
        return
    submitted = sum(1 for row in results if row["status"] == "submitted")
    failed = sum(1 for row in results if row["status"] == "failed")
    if failed:
        raise BbSyncError(f"{failed} 门课评教失败", "可加 --dry-run --headed --keep-open 排查")
    console.emit(
        {
            "pending": len(targets),
            "submitted": submitted,
            "failed": failed,
            "dry_run": dry_run,
            "items": results,
        }
    )


__all__ = ["HELP", "SUBCOMMAND", "app", "cte"]
