"""OCTE 评教编排服务。

封装浏览器会话启动、OCTE 登录态检查、待评教问卷拉取、教师名单拼接、
``composite_list`` 题型处理、干跑预览、逐门提交与错误汇总，
使 ``commands/cte.py`` 保持为纯薄的 CLI 适配层。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from playwright.sync_api import sync_playwright

from bb_sync.browser import launcher
from bb_sync.core.errors import BbSyncError, UsageError
from bb_sync.core.output import Console
from bb_sync.octe.client import CteClient, CteError
from bb_sync.octe.survey import (
    VALID_SATISFACTION,
    SurveyProfile,
    build_answer,
    build_payload,
)


@dataclass
class CteOptions:
    """一次 ``bb-sync cte`` 评教任务的运行时选项。"""

    profile: SurveyProfile
    console: Console
    satisfaction: str = "6"
    courses: list[str] | None = None
    dry_run: bool = False
    headed: bool = False
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False

    def __post_init__(self) -> None:
        self.satisfaction = self.satisfaction.strip()
        if self.satisfaction not in VALID_SATISFACTION:
            raise UsageError(
                f"满意度参数不合法：{self.satisfaction!r}",
                "请为 --satisfaction 指定 1 到 6 的整数（默认 6 表示非常满意）",
            )


@dataclass(frozen=True)
class CteItemResult:
    """单门课程的评教处理结果。"""

    course: str
    status: str  # "preview" / "submitted" / "failed"
    error: str = ""
    answers: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "course": self.course,
            "status": self.status,
        }
        if self.error:
            data["error"] = self.error
        return data


@dataclass
class CteResult:
    """一次 OCTE 评教编排的汇总结果。"""

    pending: int = 0
    dry_run: bool = False
    items: list[CteItemResult] = field(default_factory=list)

    @property
    def submitted(self) -> int:
        return sum(1 for item in self.items if item.status == "submitted")

    @property
    def failed(self) -> int:
        return sum(1 for item in self.items if item.status == "failed")

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pending": self.pending,
            "submitted": self.submitted,
            "failed": self.failed,
        }
        if self.pending > 0:
            payload["dry_run"] = self.dry_run
        payload["items"] = [item.as_dict() for item in self.items]
        return payload


def course_label(item: dict[str, Any]) -> str:
    """格式化待评教课程的展示标签。"""
    return (
        f"{item.get('subjectNo')}-{item.get('section')} "
        f"{item.get('subjectName')}（{item.get('teachers')}）"
    )


def _join_instructors(rows: list[dict[str, Any]]) -> str:
    """把 SIS 教师名单拼成逗号分隔字符串（优先中文名，缺省回退英文名）。"""
    names = [
        name
        for row in rows
        if (name := str(row.get("instrNameZhs") or row.get("instrNameEng") or "").strip())
    ]
    return ",".join(names)


def _build_teacher_info(
    questions: list[dict[str, Any]], rows: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """问卷含 ``composite_list`` 题型时，构建 ``teacherInfo`` 字段。"""
    if not any(isinstance(q, dict) and q.get("type") == "composite_list" for q in questions):
        return None
    return {"data": [{**row, "comments": row.get("comments") or ""} for row in rows]}


def _parse_questions(config: dict[str, Any], config_id: str) -> list[dict[str, Any]]:
    """解析问卷配置中的 ``jsonContent`` 题目列表。"""
    raw_content = config.get("jsonContent")
    if not isinstance(raw_content, str):
        raise CteError(
            f"问卷配置缺少题目内容：configId={config_id}",
            "问卷配置结构异常，请加 --headed --keep-open 在网页确认",
        )
    try:
        questions = json.loads(raw_content)
    except ValueError as exc:
        raise CteError(
            f"问卷题目 JSON 解析失败：configId={config_id}",
            "OCTE 返回的问卷格式异常，请加 --headed --keep-open 排查",
        ) from exc
    if not isinstance(questions, list):
        raise CteError(
            f"问卷题目列表结构异常：configId={config_id}",
            "OCTE 返回的问卷格式异常，请加 --headed --keep-open 排查",
        )
    return questions


def evaluate_pending(client: CteClient, options: CteOptions) -> CteResult:
    """在已打开的 OCTE 客户端上执行待评教筛选、干跑预览或逐门提交。"""
    console = options.console
    pending = client.list_pending()
    wanted = {code.strip().upper() for code in (options.courses or []) if code.strip()}
    targets = [
        item for item in pending if not wanted or str(item.get("subjectNo", "")).upper() in wanted
    ]
    if not targets:
        console.log("[cte] 没有待评教的课程")
        return CteResult(pending=0, dry_run=options.dry_run, items=[])

    results: list[CteItemResult] = []
    for item in targets:
        label = course_label(item)
        try:
            question_id = item.get("id")
            config_id = item.get("configId")
            if not question_id or not config_id:
                raise CteError(
                    f"待评教课程缺少必要标识（id={question_id!r}, configId={config_id!r}）",
                    "OCTE 返回的待评教记录不完整，请加 --headed --keep-open 排查",
                )

            config = client.config_content(str(config_id))
            questions = _parse_questions(config, str(config_id))
            answers = build_answer(questions, options.profile, satisfaction=options.satisfaction)

            # 前端会用 SIS 里的教师名单覆盖问卷配置里的 teachers（配置里是账号名）
            rows = client.instructors(str(question_id), str(config_id))
            joined_teachers = _join_instructors(rows)
            if joined_teachers:
                config = {**config, "teachers": joined_teachers}

            teacher_info = _build_teacher_info(questions, rows)
            if teacher_info is not None:
                answers.pop("teacherInfo", None)

            payload = build_payload(item, config, answers, teacher_info=teacher_info)
            if options.dry_run:
                console.log(f"[预览] {label}")
                for key in sorted(answers):
                    console.log(f"  {key} = {answers[key]!r}")
                results.append(CteItemResult(course=label, status="preview", answers=answers))
                continue

            client.submit(payload)
            console.success(f"[cte] 已提交：{label}")
            results.append(CteItemResult(course=label, status="submitted", answers=answers))
        except BbSyncError as exc:
            console.warn(f"[cte] 失败：{label} —— {exc}")
            results.append(CteItemResult(course=label, status="failed", error=str(exc)))

    return CteResult(pending=len(targets), dry_run=options.dry_run, items=results)


def run_cte(options: CteOptions) -> CteResult:
    """启动隔离浏览器、打开 OCTE 并完成待评教问卷编排。"""
    with (
        launcher.browser_session(
            options.console, headed=options.headed, keep_open=options.keep_open
        ) as session,
        sync_playwright() as p,
        launcher.connect(p, session) as (_browser, _context, page),
    ):
        client = CteClient(page, options.console)
        client.open()
        return evaluate_pending(client, options)


__all__ = [
    "CteItemResult",
    "CteOptions",
    "CteResult",
    "course_label",
    "evaluate_pending",
    "run_cte",
]
