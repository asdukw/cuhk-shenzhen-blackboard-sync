"""跨来源匹配与旧清单迁移共用的课程任务身份规则。"""

from __future__ import annotations

import re

from bb_sync.blackboard.models import Course, DueItem
from bb_sync.core.project import project_stage

#: 非普通任务的待办类型标签；顺序即汇总文案里的出现顺序。
#: ``assignment`` 包括公告与内容区提取的作业，和 To Do 模块的普通任务区分开。
KIND_LABELS = {"quiz": "测验", "exam": "考试", "assignment": "作业"}

#: 一次性事件：测验 / 考试日期过了只能回看。作业不同——逾期可能只是还没交，
#: 仍然要留在「已逾期」里提醒。
EVENT_KINDS = frozenset({"quiz", "exam"})


def kind_label(kind: str) -> str:
    """返回待办类型的中文标签；普通任务返回空串。"""
    return KIND_LABELS.get(kind, "")


# 只接受整行都是一种作业名称和一个编号的写法。编号之间的符号、空格不能删除。
_HOMEWORK_TITLE = re.compile(r"(homework(?: assignment)?|hw|assignment) *(?:[#:-] *)?0*([0-9]+)")


def task_title(title: str) -> str:
    """各来源和勾选迁移共用同一规则。保留文字、分词边界、编号范围和 C++ 等符号。"""
    title = " ".join(title.split()).lower()
    if match := _HOMEWORK_TITLE.fullmatch(title):
        return f"hw{match[2]}"
    scope, sep, deliverable = title.partition(" · ")
    if stage := project_stage(scope, full=True):
        return stage.lower() + sep + deliverable
    return title


def legacy_label(item: DueItem) -> str:
    """仅旧式无来源、无证据的记录兼容两种编号体系，真实扫描不能按同日绑定。"""
    if item.sources or item.deadline_evidence or item.content_id or item.evidence or item.due_text:
        return ""
    match = _HOMEWORK_TITLE.fullmatch(" ".join(item.title.split()).lower())
    return match[1] if match else ""


def content_task_title(course: Course, raw: str) -> str:
    """Content 显示名可能省去紧贴中文的课程号或末尾的「提交入口」。"""
    title = raw.strip()
    if course.code:
        title = re.sub(rf"^{re.escape(course.code)}(?![a-z0-9])[\s:：_-]*", "", title, flags=re.I)
    return re.sub(r"(?:\s+[-_]\s*|[：:]\s*)?提交入口$", "", title).strip() or raw or "未命名作业"


def grade_title_key(course: Course, title: str) -> str:
    """跨来源补日期时仅剥离带明确分隔符的课程号。"""
    if course.code:
        title = re.sub(
            rf"^{re.escape(course.code)}(?:\s*[:：_-]\s*|\s+)", "", title.strip(), flags=re.I
        )
    return task_title(title)


def grade_title_keys(course: Course, title: str) -> frozenset[str]:
    """宽松的显示名仅用于判重，不能单凭它补日期。"""
    display = task_title(content_task_title(course, title))
    return frozenset(filter(None, (grade_title_key(course, title), display)))
