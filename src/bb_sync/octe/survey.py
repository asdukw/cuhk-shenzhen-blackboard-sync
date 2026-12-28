"""把问卷 schema 变成一份「全部满意」的答卷。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

#: 满意度量表题目（1-6，6 = 非常满意）
LIKERT_PREFIX = "q"

#: 这些题不是满意度题，按语义单独处理
SPECIAL = {"q12a", "q14a"}

#: 允许的满意度分值（1-6）
VALID_SATISFACTION = frozenset({"1", "2", "3", "4", "5", "6"})

#: 必须为非空字符串的背景字段
_REQUIRED_PROFILE_FIELDS = (
    "school",
    "level",
    "year",
    "course_type",
    "gender",
    "language",
    "attendance",
    "hours_per_week",
    "expected_grade",
    "workload",
    "difficulty",
)


@dataclass
class SurveyProfile:
    """评教里的个人背景题（每门课都要填，跨课程复用）。"""

    school: str = "SDS"
    level: str = "Postgraduate"
    year: str = "Year 1"
    course_type: str = "Major Required"
    gender: str = "Male"
    language: str = "English"
    attendance: str = "91-100%"
    hours_per_week: str = "8-11"
    expected_grade: str = "A"
    workload: str = "1"
    """q12a：1 = Too Much，2 = Too Little（量表里没有「合适」这一项）"""
    difficulty: str = "1"
    """q14a：1 = Too Difficult，2 = Too Simple"""
    comment: str = ""

    def __post_init__(self) -> None:
        for field_name in _REQUIRED_PROFILE_FIELDS:
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} 必须为非空字符串")
        if not isinstance(self.comment, str):
            raise ValueError("comment 必须为字符串")
        if self.workload not in {"1", "2"}:
            raise ValueError(f"workload 仅支持 '1' 或 '2'，收到 {self.workload!r}")
        if self.difficulty not in {"1", "2"}:
            raise ValueError(f"difficulty 仅支持 '1' 或 '2'，收到 {self.difficulty!r}")

    def for_question(self, name: str) -> str | None:
        """按问卷题目名返回对应的预设背景取值。"""
        return {
            "b1": self.school,
            "b2": self.level,
            "b3": self.year,
            "b4": self.course_type,
            "b5": self.gender,
            "b6": self.language,
            "be1": self.attendance,
            "bp1": self.attendance,
            "bo1": self.attendance,
            "b7": self.hours_per_week,
            "b8": self.expected_grade,
            "q12a": self.workload,
            "q14a": self.difficulty,
        }.get(name)

    def as_dict(self) -> dict[str, str]:
        """序列化为纯字典，便于调试与日志展示。"""
        return {
            "school": self.school,
            "level": self.level,
            "year": self.year,
            "course_type": self.course_type,
            "gender": self.gender,
            "language": self.language,
            "attendance": self.attendance,
            "hours_per_week": self.hours_per_week,
            "expected_grade": self.expected_grade,
            "workload": self.workload,
            "difficulty": self.difficulty,
            "comment": self.comment,
        }


def _options(question: dict[str, Any]) -> list[dict[str, Any]]:
    raw = question.get("options")
    if not isinstance(raw, list):
        return []
    return [option for option in raw if isinstance(option, dict)]


def build_answer(
    questions: list[dict[str, Any]], profile: SurveyProfile, *, satisfaction: str = "6"
) -> dict[str, Any]:
    """按 schema 生成答卷字段（不含 teacherInfo 这类需要额外数据的项）。"""
    answers: dict[str, Any] = {}
    for question in questions:
        if not isinstance(question, dict):
            continue
        kind = question.get("type")
        name = question.get("name")
        if not isinstance(name, str) or not name or kind in {"text", "image"}:
            continue
        if kind == "textarea":
            answers[name] = profile.comment
            continue
        options = _options(question)
        values = [str(option["value"]) for option in options if option.get("value") is not None]
        if kind == "checkbox":
            answers[name] = ["N/A"] if "N/A" in values else values[:1]
            continue
        if kind == "radio":
            fixed = profile.for_question(name)
            if fixed is not None and fixed in values:
                answers[name] = fixed
            elif name == "q18" or (name.startswith(LIKERT_PREFIX) and name not in SPECIAL):
                answers[name] = satisfaction
            else:
                answers[name] = values[0] if values else ""
            continue
        if kind == "dropdown":
            answers[name] = values[0] if values else ""
    return answers


def build_payload(
    item: dict[str, Any],
    config: dict[str, Any],
    answers: dict[str, Any],
    *,
    teacher_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """拼出 ``POST /cte/questionnaire-answer/create`` 的请求体。"""
    base = {
        key: config[key]
        for key in (
            "configId",
            "subjectNo",
            "subjectName",
            "term",
            "termNbr",
            "teachers",
            "section",
            "templateId",
        )
        if key in config
    }
    base["questionId"] = item["id"]
    full = {**base, **answers}
    payload: dict[str, Any] = dict(full)
    payload["jsonData"] = json.dumps(full, ensure_ascii=False)
    if teacher_info is not None:
        payload["teacherInfo"] = json.dumps(teacher_info, ensure_ascii=False)
    return payload


__all__ = [
    "LIKERT_PREFIX",
    "SPECIAL",
    "VALID_SATISFACTION",
    "SurveyProfile",
    "build_answer",
    "build_payload",
]
