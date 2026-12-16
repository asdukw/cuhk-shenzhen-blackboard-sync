"""SIS 课程查询结果的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass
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


__all__ = [
    "Cart",
    "CartChange",
    "CartItem",
    "Course",
    "LookupResult",
    "Meeting",
    "Option",
    "Section",
]
