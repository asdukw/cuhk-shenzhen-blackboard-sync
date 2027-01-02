"""SIS 课程查询结果的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Option:
    """SIS 下拉框中的一项。"""

    value: str
    label: str


@dataclass(frozen=True)
class Meeting:
    """一个教学班的某条上课安排。"""

    days_times: str
    room: str
    instructor: str
    dates: str

    def as_dict(self) -> dict[str, str]:
        return {
            "days_times": self.days_times,
            "room": self.room,
            "instructor": self.instructor,
            "dates": self.dates,
        }


@dataclass(frozen=True)
class Section:
    """SIS 的一个教学班。"""

    section: str
    component: str
    class_number: str
    status: str
    campus: str
    instruction_mode: str
    capacity: int | None
    enrolled: int | None
    available_seats: int | None
    waitlist_capacity: int | None
    waitlist_total: int | None
    consent: str
    meetings: list[Meeting]

    def as_dict(self) -> dict[str, Any]:
        return {
            "section": self.section,
            "component": self.component,
            "class_number": self.class_number,
            "status": self.status,
            "campus": self.campus,
            "instruction_mode": self.instruction_mode,
            "capacity": self.capacity,
            "enrolled": self.enrolled,
            "available_seats": self.available_seats,
            "waitlist_capacity": self.waitlist_capacity,
            "waitlist_total": self.waitlist_total,
            "consent": self.consent,
            "meetings": [meeting.as_dict() for meeting in self.meetings],
        }


@dataclass(frozen=True)
class Course:
    """一门 SIS 课程的详情与教学班列表。"""

    code: str
    title: str
    units: str
    grading_basis: str
    description: str
    textbook: str
    sections: list[Section]

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "title": self.title,
            "units": self.units,
            "grading_basis": self.grading_basis,
            "description": self.description,
            "textbook": self.textbook,
            "sections": [section.as_dict() for section in self.sections],
        }


@dataclass(frozen=True)
class LookupResult:
    """一次 SIS 课程查询的完整结果。"""

    term_code: str
    term_label: str
    career_code: str
    career_label: str
    courses: list[Course]

    def as_dict(self) -> dict[str, Any]:
        return {
            "term": {"code": self.term_code, "label": self.term_label},
            "career": {"code": self.career_code, "label": self.career_label},
            "courses": [course.as_dict() for course in self.courses],
        }


@dataclass(frozen=True)
class CartItem:
    """购物车中的一门课。"""

    course_code: str
    title: str
    section: str
    component: str
    class_number: str
    days_times: str
    room: str
    instructor: str
    units: str
    status: str

    def as_dict(self) -> dict[str, str]:
        return {
            "course_code": self.course_code,
            "title": self.title,
            "section": self.section,
            "component": self.component,
            "class_number": self.class_number,
            "days_times": self.days_times,
            "room": self.room,
            "instructor": self.instructor,
            "units": self.units,
            "status": self.status,
        }


@dataclass(frozen=True)
class Cart:
    """SIS 购物车当前状态。"""

    term_label: str
    items: list[CartItem]

    def as_dict(self) -> dict[str, Any]:
        return {
            "term": self.term_label,
            "count": len(self.items),
            "items": [item.as_dict() for item in self.items],
        }


@dataclass(frozen=True)
class CartChange:
    """一次购物车变更（add / remove）的结果。"""

    action: str
    term_label: str
    message: str
    cart: Cart
    hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "term": self.term_label,
            "message": self.message,
            "hint": self.hint,
            "count": len(self.cart.items),
            "items": [item.as_dict() for item in self.cart.items],
        }


@dataclass(frozen=True)
class AssessmentItem:
    """Course Outline 中的一项考核方式与权重。"""

    component: str
    weight: float | None
    weight_text: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "component": self.component,
            "weight": self.weight,
            "weight_text": self.weight_text,
        }


@dataclass(frozen=True)
class CourseComponentItem:
    """Course Outline 中的周学时安排（Course components）。"""

    activity: str
    hours_per_week: float | None
    hours_text: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "activity": self.activity,
            "hours_per_week": self.hours_per_week,
            "hours_text": self.hours_text,
        }


@dataclass(frozen=True)
class ReadingItem:
    """Course Outline 中的一条参考书目 / 阅读材料。"""

    reading_type: str
    title: str
    chapter: str = ""
    isbn: str = ""
    author: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "reading_type": self.reading_type,
            "title": self.title,
            "chapter": self.chapter,
            "isbn": self.isbn,
            "author": self.author,
        }


@dataclass(frozen=True)
class TeachingPlanItem:
    """Course Outline 中的一条周次教学计划（Indicative teaching plan）。"""

    week: str
    content: str

    def as_dict(self) -> dict[str, str]:
        return {
            "week": self.week,
            "content": self.content,
        }


@dataclass(frozen=True)
class GradeDescriptorItem:
    """Course Outline 中的一条等级评分标准（Grade descriptor）。"""

    grade: str
    description: str
    note: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "grade": self.grade,
            "description": self.description,
            "note": self.note,
        }


@dataclass(frozen=True)
class CourseOutline:
    """一门 SIS 课程的官方 Course Outline（来自 Browse Catalog）。"""

    code: str
    title: str
    headline: str = ""
    has_outline: bool = False
    notice: str = ""
    career: str = ""
    units: str = ""
    grading_basis: str = ""
    campus: str = ""
    academic_group: str = ""
    academic_org: str = ""
    language: str = ""
    description_en: str = ""
    description_zh: str = ""
    prerequisites: str = ""
    corequisites: str = ""
    learning_outcomes: str = ""
    syllabus: str = ""
    feedback: str = ""
    assessment: list[AssessmentItem] = field(default_factory=list)
    grade_type: str = ""
    grade_descriptors: list[GradeDescriptorItem] = field(default_factory=list)
    readings: list[ReadingItem] = field(default_factory=list)
    components: list[CourseComponentItem] = field(default_factory=list)
    teaching_plan: list[TeachingPlanItem] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "title": self.title,
            "headline": self.headline,
            "has_outline": self.has_outline,
            "notice": self.notice,
            "career": self.career,
            "units": self.units,
            "grading_basis": self.grading_basis,
            "campus": self.campus,
            "academic_group": self.academic_group,
            "academic_org": self.academic_org,
            "language": self.language,
            "description_en": self.description_en,
            "description_zh": self.description_zh,
            "prerequisites": self.prerequisites,
            "corequisites": self.corequisites,
            "learning_outcomes": self.learning_outcomes,
            "syllabus": self.syllabus,
            "feedback": self.feedback,
            "assessment": [item.as_dict() for item in self.assessment],
            "grade_type": self.grade_type,
            "grade_descriptors": [item.as_dict() for item in self.grade_descriptors],
            "readings": [item.as_dict() for item in self.readings],
            "components": [item.as_dict() for item in self.components],
            "teaching_plan": [item.as_dict() for item in self.teaching_plan],
        }


@dataclass(frozen=True)
class OutlineLookupResult:
    """一次 SIS Course Outline 查询的完整结果。"""

    courses: list[CourseOutline]

    def as_dict(self) -> dict[str, Any]:
        return {
            "count": len(self.courses),
            "courses": [course.as_dict() for course in self.courses],
        }


__all__ = [
    "AssessmentItem",
    "Cart",
    "CartChange",
    "CartItem",
    "Course",
    "CourseComponentItem",
    "CourseOutline",
    "GradeDescriptorItem",
    "LookupResult",
    "Meeting",
    "Option",
    "OutlineLookupResult",
    "ReadingItem",
    "Section",
    "TeachingPlanItem",
]
