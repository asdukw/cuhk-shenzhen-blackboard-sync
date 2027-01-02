"""``bb-sync sis`` —— 通过学校 VPN 查询 SIS 课程信息与购物车。"""

from __future__ import annotations

from collections.abc import Sequence

import typer

from bb_sync.context import Context
from bb_sync.core.errors import BbSyncError, UsageError
from bb_sync.core.output import Console
from bb_sync.sis import service as sis_service
from bb_sync.sis.models import (
    AssessmentItem,
    Cart,
    CartChange,
    Course,
    CourseComponentItem,
    CourseOutline,
    LookupResult,
    OutlineLookupResult,
)
from bb_sync.sis.parsing import CourseCode, clean_text, parse_course_code

HELP = """查询 SIS（Student Information System）的课程信息、官方课程大纲与购物车。

使用 bb-sync 已保存的凭据自动登录 vpn.cuhk.edu.cn，再经 ADFS 进入 SIS：
- course：在 Class Search 查询学期教学班、教师、时间地点、容量与选课限制；
- outline：在 Browse Catalog 查询校级审批 Course Outline（考核方式与权重、
  先修课、授课语言、周学时、大纲、参考书目与周次计划）；
- cart / add / remove：查看或修改 Shopping Cart（add 不会点最终 Enroll，
  remove 不影响已正式选上的课）。

示例：
  bb-sync sis course MDS5111                     查 SIS 当前学期的 Python Programming
  bb-sync sis course MDS5111 --term next         查下一个教学学期
  bb-sync sis course MDS5111 MDS5112 --term 2026-27-2
  bb-sync --json sis course MDS5111 --term next  机器可读 JSON
  bb-sync sis outline DDA5001 MDS5111            查官方 Course Outline 与考核方式
  bb-sync --json sis outline DDA5001 MDS5111     结构化大纲完整 JSON
  bb-sync sis cart                               查看购物车
  bb-sync sis add 1124                           把 class number 1124 加入购物车
  bb-sync sis remove 1124                        从购物车移除 class number 1124
"""

app = typer.Typer(
    help="查询 SIS 课程、课程大纲与购物车（经学校 VPN）",
    no_args_is_help=True,
    add_completion=False,
)


def _lookup(
    codes: Sequence[CourseCode],
    *,
    term: str,
    career: str,
    console: Console,
    headed: bool,
    keep_open: bool,
) -> LookupResult:
    """委托服务层执行一次课程查询（保留薄包装便于离线 CLI 测试替换）。"""
    return sis_service.lookup_courses(
        codes,
        term=term,
        career=career,
        console=console,
        headed=headed,
        keep_open=keep_open,
    )


def _outline(
    codes: Sequence[CourseCode],
    *,
    career: str,
    console: Console,
    headed: bool,
    keep_open: bool,
) -> OutlineLookupResult:
    """委托服务层执行一次课程大纲查询（保留薄包装便于离线 CLI 测试替换）。"""
    return sis_service.lookup_outlines(
        codes,
        career=career,
        console=console,
        headed=headed,
        keep_open=keep_open,
    )


def _cart_action(
    *,
    action: str,
    class_number: str | None,
    console: Console,
    headed: bool,
    keep_open: bool,
) -> Cart | CartChange:
    """委托服务层执行购物车读取或变更（保留薄包装便于离线 CLI 测试替换）。"""
    return sis_service.cart_action(
        action=action,
        class_number=class_number,
        console=console,
        headed=headed,
        keep_open=keep_open,
    )


def _optional(value: int | None) -> str:
    return "-" if value is None else str(value)


def _print_course(console: Console, course: Course, result: LookupResult) -> None:
    console.print_raw(f"{course.code}  {course.title}")
    meta = [
        result.term_label,
        result.career_label,
        course.units or "学分未知",
        f"评分方式：{course.grading_basis or '-'}",
    ]
    console.print_raw("  " + " | ".join(meta))
    if course.description:
        console.print_raw(f"  简介：{course.description}")
    if course.textbook:
        console.print_raw(f"  教材：{course.textbook}")
    for section in course.sections:
        console.print_raw("")
        section_meta = [
            f"{section.section}-{section.component}({section.class_number})",
            section.status or "-",
        ]
        if section.instruction_mode:
            section_meta.append(section.instruction_mode)
        if section.campus:
            section_meta.append(section.campus)
        console.print_raw("  " + " | ".join(section_meta))
        for meeting in section.meetings:
            console.print_raw(
                f"    时间：{meeting.days_times} | 地点：{meeting.room} | "
                f"教师：{meeting.instructor} | 日期：{meeting.dates}"
            )
        availability = (
            f"    已选 {_optional(section.enrolled)} / {_optional(section.capacity)} | "
            f"余量 {_optional(section.available_seats)} | "
            f"Waitlist {_optional(section.waitlist_total)} / {_optional(section.waitlist_capacity)}"
        )
        if section.consent:
            availability += f" | 选课限制：{section.consent}"
        console.print_raw(availability)


def _print_result(console: Console, result: LookupResult) -> None:
    for index, course in enumerate(result.courses):
        if index:
            console.print_raw("")
        _print_course(console, course, result)


def _format_number(value: float) -> str:
    rounded = round(value, 2)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:g}"


def _format_weight(item: AssessmentItem) -> str:
    if item.weight is not None:
        return f"{_format_number(item.weight)}%"
    return item.weight_text or "-"


def _format_component(item: CourseComponentItem) -> str:
    if item.hours_per_week is not None:
        hours = f"{_format_number(item.hours_per_week)}h/周"
    elif item.hours_text:
        hours = f"{item.hours_text}h/周"
    else:
        hours = "-"
    return f"{item.activity} {hours}" if item.activity else hours


def _summarize(text: str, *, limit: int = 240) -> str:
    single = clean_text(text)
    if len(single) <= limit:
        return single
    return single[: limit - 1].rstrip() + "…"


def _print_outline(console: Console, item: CourseOutline) -> None:
    heading = f"{item.code}  {item.title}" if item.title else item.code
    console.print_raw(heading)
    meta: list[str] = []
    if item.career:
        meta.append(item.career)
    if item.units:
        units_label = item.units if "unit" in item.units.casefold() else f"{item.units} units"
        meta.append(units_label)
    if item.grading_basis:
        meta.append(f"评分方式：{item.grading_basis}")
    if item.language:
        meta.append(f"授课语言：{item.language}")
    if meta:
        console.print_raw("  " + " | ".join(meta))

    org_meta: list[str] = []
    if item.academic_group:
        org_meta.append(f"学院：{item.academic_group}")
    if item.campus:
        org_meta.append(f"校区：{item.campus}")
    if org_meta:
        console.print_raw("  " + " | ".join(org_meta))

    if not item.has_outline:
        detail = f"（{item.notice}）" if item.notice else ""
        console.print_raw(f"  课程大纲：SIS 暂无官方 Course Outline{detail}")
        if item.description_en:
            console.print_raw(f"  简介：{_summarize(item.description_en)}")
        return

    if item.prerequisites:
        console.print_raw(f"  先修课：{_summarize(item.prerequisites, limit=200)}")
    if item.corequisites:
        console.print_raw(f"  同修课：{_summarize(item.corequisites, limit=200)}")

    if item.assessment:
        console.print_raw("  考核方式（Assessment Scheme）：")
        for row in item.assessment:
            label = row.component or "(未命名)"
            console.print_raw(f"    - {label}: {_format_weight(row)}")
        console.print_raw(
            "    （注：SIS 课程大纲为校级审批基准，当学期具体占比以 Blackboard Course Outline 为准）"
        )
    else:
        console.print_raw("  考核方式（Assessment Scheme）：（未填写）")

    if item.components:
        comp_text = " | ".join(_format_component(comp) for comp in item.components)
        console.print_raw(f"  周学时（Course Components）：{comp_text}")

    summary = item.syllabus or item.description_en
    if summary:
        label = "大纲摘要" if item.syllabus else "课程简介"
        console.print_raw(f"  {label}：{_summarize(summary)}")

    extras: list[str] = []
    if item.readings:
        extras.append(f"参考书目 {len(item.readings)} 条")
    if item.teaching_plan:
        extras.append(f"周次计划 {len(item.teaching_plan)} 项")
    if extras:
        console.print_raw(f"  其他：{' | '.join(extras)}（完整内容见 --json）")


def _print_outlines(console: Console, result: OutlineLookupResult) -> None:
    for index, item in enumerate(result.courses):
        if index:
            console.print_raw("")
        _print_outline(console, item)


def _print_cart(console: Console, cart: Cart) -> None:
    console.print_raw(f"Shopping Cart  {cart.term_label or '(学期未知)'}")
    if not cart.items:
        console.print_raw("  购物车为空")
        return
    for item in cart.items:
        heading = f"  {item.course_code} {item.section}({item.class_number})"
        if item.title:
            heading = f"{heading}  {item.title}"
        console.print_raw(heading)
        console.print_raw(
            f"    {item.days_times} | {item.room} | {item.instructor} | "
            f"{item.units} | {item.status}"
        )


@app.command("course")
def course(
    ctx: typer.Context,
    codes: list[str] = typer.Argument(..., help="课程代码，如 MDS5111（可多个）"),
    term: str = typer.Option(
        "current",
        "--term",
        help='学期：current / next / 2026-27-2 / 2620 / "2026-27 Term 2"',
    ),
    career: str = typer.Option(
        "TPG",
        "--career",
        help="Career：TPG（授课型研究生，默认）/ UG / RPG 等",
    ),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """只读查询 SIS 课程详情（不会选课或修改数据）。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    parsed = [parse_course_code(raw) for raw in codes]
    if not parsed:
        raise UsageError("至少提供一个课程代码", "示例：bb-sync sis course MDS5111")

    result = _lookup(
        parsed,
        term=term,
        career=career,
        console=console,
        headed=headed,
        keep_open=keep_open,
    )
    console.emit(result.as_dict())
    if not console.json_mode:
        _print_result(console, result)


@app.command("outline")
def outline(
    ctx: typer.Context,
    codes: list[str] = typer.Argument(..., help="课程代码，如 DDA5001 MDS5111（可多个）"),
    career: str = typer.Option(
        "",
        "--career",
        help="多 offering 时优先匹配的 Career（如 TPG / UG；默认自动）",
    ),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """只读查询 SIS Browse Catalog 中的官方 Course Outline（考核方式、大纲与学时）。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    parsed = [parse_course_code(raw) for raw in codes]
    if not parsed:
        raise UsageError("至少提供一个课程代码", "示例：bb-sync sis outline DDA5001")

    result = _outline(
        parsed,
        career=career,
        console=console,
        headed=headed,
        keep_open=keep_open,
    )
    console.emit(result.as_dict())
    if not console.json_mode:
        _print_outlines(console, result)


def _cart_command(
    ctx: typer.Context,
    *,
    action: str,
    class_number: str | None,
    headed: bool,
    keep_open: bool,
) -> None:
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    result = _cart_action(
        action=action,
        class_number=class_number,
        console=console,
        headed=headed,
        keep_open=keep_open,
    )
    if isinstance(result, CartChange) and result.hint:
        raise BbSyncError(
            f"{result.action} 未生效：SIS 拒绝了这次购物车操作",
            result.hint,
        )
    console.emit(result.as_dict())
    if console.json_mode:
        return
    if isinstance(result, CartChange):
        if result.message:
            console.print_raw(f"提示：{result.message}")
        _print_cart(console, result.cart)
    else:
        _print_cart(console, result)


@app.command("cart")
def cart(
    ctx: typer.Context,
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """只读查看 SIS 购物车内容。"""
    _cart_command(
        ctx,
        action="cart",
        class_number=None,
        headed=headed,
        keep_open=keep_open,
    )


@app.command("add")
def add(
    ctx: typer.Context,
    class_number: str = typer.Argument(..., help="Class Nbr，如 1124（不是课程代码）"),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """把教学班加入 SIS 购物车（只进购物车，不正式选课）。"""
    _cart_command(
        ctx,
        action="add",
        class_number=class_number.strip(),
        headed=headed,
        keep_open=keep_open,
    )


@app.command("remove")
def remove(
    ctx: typer.Context,
    class_number: str = typer.Argument(..., help="Class Nbr，如 1124（不是课程代码）"),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """从 SIS 购物车移除教学班（不影响已正式选上的课）。"""
    _cart_command(
        ctx,
        action="remove",
        class_number=class_number.strip(),
        headed=headed,
        keep_open=keep_open,
    )


__all__ = ["HELP", "add", "app", "cart", "course", "outline", "remove"]
