"""``bb-sync grades`` —— 只读查询各课程成绩与总评。

模块顶层只导入 Typer / 轻量模型，:mod:`bb_sync.core.service` 在命令函数内延迟导入，
保证 ``bb-sync grades --help`` 不把 Playwright / pydantic / rich 拖进冷启动路径。
"""

from __future__ import annotations

import typer

from bb_sync.blackboard.grades_parsing import field_text, score_text, status_label
from bb_sync.blackboard.models import CourseGrades, GradesStats, WeightsInfo
from bb_sync.context import Context
from bb_sync.core.output import Console

HELP = """只读查询 Blackboard My Grades 中各课程的成绩项与总评。

数据来自课程 My Grades 页面；不会上传、提交或修改任何内容。默认查询全部（未退役）课程，
按课程分组输出名称、得分、满分、权重、类别 / 截止、是否公布与 Total / Weighted Total。
加 --write 会把每门课的成绩写入对应课程目录下的 grades.md（覆盖式更新，默认不写盘）。

若 config.yaml 的 weights 里配置了该课程的类别权重（如 Homework: 30），会额外输出
「按配置权重估算」的加权结果并标注来源 config:<课程代码>；这只是估算，不代表官方
Total。未配置权重的课程只显示 My Grades 页面数据，不显示估算也不报错；页面没有的
weight / category 字段仍保持留空。

旧学期遗留行（状态 upcoming、未公布、无分数，且截止日期早于课程标题里的本学期起点）
默认隐藏；需要排查时加 --include-stale 显示并标记。

页面 Total / Weighted Total 与可见已评分项之和不一致（超出 0.5 分容差）时只加一句提示，
说明页面 Total 含学生端不可见的项目；总评数值一律以页面原值为准，不做累计或修正。

示例：
  bb-sync grades                          查询全部课程成绩（读取配置权重）
  bb-sync grades --course CSC5010         只看指定课程（可重复）
  bb-sync grades --include-retired        临时包含配置里已退役的课程
  bb-sync grades --include-stale          临时显示旧学期遗留的 upcoming 行
  bb-sync grades --write                  同时写入各课程目录的 grades.md
  bb-sync --json grades --course CSC5010  输出机器可读 JSON
  bb-sync grades --headed                 有头模式（首次登录 / 观察页面）
"""

app = typer.Typer(help=HELP.splitlines()[0], add_completion=False)


def _print_human(console: Console, stats: GradesStats) -> None:
    """人读模式按课程分块输出，未公布字段用「未公布 / -」占位。"""
    for index, course in enumerate(stats.courses):
        if index:
            console.print_raw("")
        label = course.course_label
        if course.course_title and course.course_title != label:
            console.print_raw(f"{label}  {course.course_title}")
        else:
            console.print_raw(label)

        _print_totals(console, course)
        _print_weights(console, course.weights)
        if course.hidden_stale:
            console.print_raw(
                f"  已隐藏 {course.hidden_stale} 条旧学期遗留项，--include-stale 查看"
            )
        for item in course.items:
            console.print_raw(f"  {item.title}")
            meta = [
                f"得分 {score_text(item.grade, '', published=item.published)}",
                f"满分 {field_text(item.points_possible)}",
                f"状态 {status_label(item.status)}",
                "已公布" if item.published else "未公布",
            ]
            if item.weight:
                meta.append(f"权重 {item.weight}")
            if item.weight_category:
                meta.append(
                    f"配置权重 {item.weight_category} {_number_text(item.weight_percent or 0)}%"
                )
            if item.category:
                meta.append(f"类别 {item.category}")
            if item.stale:
                meta.append("旧学期遗留")
            if item.due_text:
                meta.append(f"截止 {item.due_text}")
            console.print_raw("    " + "  |  ".join(meta))
            if item.last_activity:
                console.print_raw(f"    最后活动: {item.last_activity}")
            if item.feedback:
                console.print_raw(f"    反馈: {item.feedback}")
            console.print_raw("")
        if not course.items:
            console.print_raw("  没有可显示的评分项")
        if course.path:
            console.print_raw(f"  已写入 {course.path}")


def _number_text(value: float) -> str:
    """权重数值的紧凑显示：30.0 → 30，12.5 保留一位。"""
    rounded = round(float(value), 2)
    return str(int(rounded)) if rounded.is_integer() else f"{rounded:g}"


def _print_weights(console: Console, weights: WeightsInfo | None) -> None:
    """输出权重来源、类别权重与「按配置权重估算」结果。"""
    if weights is None:
        return
    console.print_raw(f"  权重来源: {weights.source}（手动配置）")
    if weights.categories:
        table = "  |  ".join(
            f"{category.name} {_number_text(category.weight)}%" for category in weights.categories
        )
        console.print_raw(f"  权重表: {table}（合计 {_number_text(weights.total_weight)}%）")
    if weights.detail and abs(weights.total_weight - 100.0) > 1e-6:
        console.print_raw(f"  提示: {weights.detail}")
    estimate = weights.estimate
    if estimate is None:
        return
    if estimate.available:
        score = _number_text(estimate.current_score or 0)
        console.print_raw(
            "  按配置权重估算: "
            f"已评分权重 {_number_text(estimate.graded_weight)}%  |  "
            f"已获得 {_number_text(estimate.earned_weight)}/{_number_text(weights.total_weight)}  |  "
            f"当前折算 {score}（{estimate.note}）"
        )
    else:
        console.print_raw(f"  按配置权重估算: 暂无可用于估算的已评分条目（{estimate.note}）")
    if estimate.unmapped_items:
        console.print_raw(f"  未归因条目: {'、'.join(estimate.unmapped_items)}")


def _print_totals(console: Console, course: CourseGrades) -> None:
    parts: list[str] = []
    for summary in (course.total, course.weighted_total):
        if summary is None:
            continue
        score = score_text(summary.grade, summary.points_possible, published=True)
        weight = f"（权重 {summary.weight}）" if summary.weight else ""
        parts.append(f"{summary.title}: {score}{weight}")
    console.print_raw("  总评: " + ("  |  ".join(parts) if parts else "-"))
    check = course.total_check
    if check is not None and check.mismatch:
        console.print_raw(
            f"  提示: 页面 {check.summary} "
            f"{_number_text(check.page_grade)}/{_number_text(check.page_points)} 与可见已评分项合计 "
            f"{_number_text(check.visible_grade)}/{_number_text(check.visible_points)} 不一致；"
            "页面 Total 含学生端不可见的项目，可见项合计仅供参照，总评一律以页面原值为准"
        )


@app.command("grades")
def grades(
    ctx: typer.Context,
    course: list[str] = typer.Option(
        None, "--course", help="只看指定课程代码（可多次），如 --course CSC5010"
    ),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
    include_retired: bool = typer.Option(
        False, "--include-retired", help="临时包含已退役课程（不取消配置里的 retired 状态）"
    ),
    include_stale: bool = typer.Option(
        False,
        "--include-stale",
        help="临时显示旧学期遗留的 upcoming 行（默认隐藏；JSON 中标记 stale: true）",
    ),
    write: bool = typer.Option(
        False, "--write", help="将每门课的成绩写入对应课程目录的 grades.md（默认不写盘）"
    ),
) -> None:
    """查询各课程成绩与总评。"""
    from bb_sync.core import service

    app_ctx: Context = ctx.obj
    console = app_ctx.console
    settings, config_path = app_ctx.load_settings()

    options = service.GradesOptions(
        console=console,
        courses=course or None,
        retired=list(settings.retired),
        include_retired=include_retired,
        include_stale=include_stale,
        headed=headed,
        keep_open=keep_open,
        write=write,
        root=service.plan_root(settings, config_path, None),
        course_dirs=dict(settings.course_dirs),
        weights=dict(settings.weights),
    )
    stats = service.collect_grades(options)

    if not stats.courses:
        console.log("[grades] 没有可显示的成绩")
    console.emit(stats.as_dict())
    if not console.json_mode:
        _print_human(console, stats)


__all__ = ["HELP", "app", "grades"]
