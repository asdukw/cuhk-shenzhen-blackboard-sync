"""``bb-sync sis`` —— 通过学校 VPN 查询 SIS 课程信息与购物车。"""

from __future__ import annotations

from collections.abc import Sequence

import typer
from playwright.sync_api import sync_playwright

from bb_sync.browser.launcher import browser_session, connect
from bb_sync.context import Context
from bb_sync.core.errors import BbSyncError, UsageError
from bb_sync.core.output import Console
from bb_sync.sis.client import SisClient
from bb_sync.sis.models import Cart, CartChange, Course, LookupResult
from bb_sync.sis.parsing import CourseCode, parse_course_code

SUBCOMMAND = "sis"
HELP = """查询 SIS（Student Information System）的课程信息与购物车。

使用 bb-sync 已保存的凭据自动登录 vpn.cuhk.edu.cn，再经 ADFS 进入 SIS
Class Search 或 Shopping Cart；查询课程代码的学期、学分、Grading basis、简介、
上课安排、容量和选课限制，或把教学班加入 / 移出购物车。add 只写购物车，不会点
最终的 Enroll；remove 不影响已正式选上的课。

示例：
  bb-sync sis course MDS5111                     查 SIS 当前学期的 Python Programming
  bb-sync sis course MDS5111 --term next         查下一个教学学期
  bb-sync sis course MDS5111 MDS5112 --term 2026-27-2
  bb-sync --json sis course MDS5111 --term next   机器可读 JSON
  bb-sync sis cart                              查看购物车
  bb-sync sis add 1124                          把 class number 1124 加入购物车
  bb-sync sis remove 1124                       从购物车移除 class number 1124
"""

app = typer.Typer(
    help="查询 SIS 课程与购物车（经学校 VPN）", no_args_is_help=True, add_completion=False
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
    """启动隔离浏览器并执行一次查询（单独成函数以便离线测试替换）。"""
    with (
        browser_session(console, headed=headed, keep_open=keep_open) as session,
        sync_playwright() as p,
        connect(p, session) as (_browser, _context, page),
    ):
        client = SisClient(page, console, headed=headed)
        return client.lookup(codes, term=term, career=career)


def _cart_action(
    *,
    action: str,
    class_number: str | None,
    console: Console,
    headed: bool,
    keep_open: bool,
) -> Cart | CartChange:
    """执行购物车读取或变更（单独成函数以便离线测试替换）。"""
    with (
        browser_session(console, headed=headed, keep_open=keep_open) as session,
        sync_playwright() as p,
        connect(p, session) as (_browser, _context, page),
    ):
        client = SisClient(page, console, headed=headed)
        if action == "cart":
            return client.cart()
        if class_number is None:
            raise UsageError("缺少 class number", "示例：bb-sync sis add 1124")
        if action == "add":
            return client.add(class_number)
        return client.remove(class_number)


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


def _print_cart(console: Console, cart: Cart) -> None:
    console.print_raw(f"Shopping Cart  {cart.term_label or '(学期未知)'}")
    if not cart.items:
        console.print_raw("  购物车为空")
        return
    for item in cart.items:
        console.print_raw(f"  {item.course_code} {item.section}({item.class_number})  {item.title}")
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


__all__ = ["HELP", "SUBCOMMAND", "add", "app", "cart", "course", "remove"]
