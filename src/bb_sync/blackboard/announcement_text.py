"""从公告标题和正文中识别交付物、作业名称及其对应的截止依据。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from itertools import pairwise

from bb_sync.blackboard import events
from bb_sync.blackboard.models import DeadlineEvidence
from bb_sync.core.deadline_text import (
    CLOSING_RE,
    DEADLINE_LIST_HEADING,
    DEADLINE_LIST_ITEM,
    deadline_clauses,
    deadline_groups,
    deadline_stamps,
    excluded_notice,
    find_dates,
)
from bb_sync.core.deadline_time import extract_times
from bb_sync.core.project import project_stage
from bb_sync.core.submission import (
    ACTION,
    ADMIN_DEADLINE,
    ASSIGNMENT_NUMBERED_RE,
    NEGATED,
    OWN_SOLUTION,
    PAPER_RE,
    PROJECT_REPORT,
    PROJECT_VIDEO,
    SHARED_TASK,
    SUBMIT,
    TASK_NUMBER,
    TEACHER_UPLOAD,
    WORK_OBJECT_RE,
    different_copy,
    independent_requirement,
    is_student_request,
)

#: 不带编号的作业名（Homework on Probabilistic Reasoning、Lab on sorting）。
#: 编号不再是硬性要求：教务也会用主题式命名，强制编号会把这类截止整条漏掉。
#: 主题必须显式跟在 on / about 后面——只出现一个 ``project`` 的裸词（如
#: ``Final project report``）分不清是不是截止，宁可不收。
_ASSIGNMENT_TOPIC_RE = re.compile(
    r"\b(?:homework|hw|assignment|project|lab|problem\s+set|pset)\b"
    r"\s+(?:on|about)\s+[A-Za-z][A-Za-z0-9'\u2019\- \t]{2,60}",
    re.IGNORECASE,
)

#: 主题式名字后面常跟着谓语（「… is assigned.」「… is due」），截掉保持标签可读。
_ASSIGNMENT_TAIL_RE = re.compile(
    r"\s+(?:is|are|was|were|has|have|had|will|would|shall|should|can|could|may|might"
    r"|due|deadline|submission|submit)\b.*$",
    re.IGNORECASE,
)

_ASSIGNMENT_LINK = re.compile(
    r"(?:\b(?:under|via|to|in) (?:the )?assignment(?: (?:named|called))?|作业入口|作业名为)"
    r"\s*[:：]?\s*[“\"「]([^”\"」\n]{1,150})[”\"」]",
    re.I,
)
PROJECT_SCOPE = re.compile(
    r"\b(?:final|course|group|capstone|term|midterm) project\b(?!\s*(?:#?\d|part\b))", re.I
)
_UNNAMED_WORK = re.compile(
    WORK_OBJECT_RE.pattern
    + r"|\b(?:work|essay|document|pdf|veriguide|answers?|hard copy|soft copy)\b"
    r"|电子版|纸质版|幻灯片|文档|附件|答卷|视频|\bvideo\b",
    re.I,
)
# 区分“参考解答已发布”和“参考示例，提交自己的作业”。
_REFERENCE_TITLE = re.compile(
    r"\b(?:examples?|templates?|solutions?|answer key|sample answers?)\b"
    r"|示例|样例|参考(?:答案|解答)|习题解答|答案发布|上传教程",
    re.I,
)


def _clean_assignment_label(text: str) -> str:
    """把抽到的作业名压成一行，并截掉后面的谓语与标点。"""
    label = re.sub(r"\s+", " ", text).strip(" -—:：*。.,;")
    label = _ASSIGNMENT_TAIL_RE.sub("", label)
    return label.strip(" -—:：*。.,;")


def _numbered_tasks(text: str) -> list[str]:
    """仅紧邻的并列编号共享日期。提交动作前的背景示例和动作后的参考材料不参与。"""
    matches = list(TASK_NUMBER.finditer(text))
    if not matches:
        return []
    if action := SUBMIT.search(text):
        after = [m for m in matches if m.start() >= action.end()]
        if after:
            matches = after
    names = [matches[0][0]]
    for left, right in pairwise(matches):
        if not events.EVENT_JOIN.fullmatch(text[left.end() : right.start()]):
            break
        names.append(right[0])
    return [project_stage(name, full=True) or _clean_assignment_label(name) for name in names]


def _project_labels(scope: str, request: str) -> list[str]:
    """区分独立提交的报告与视频。打包提交时，压缩包内文件不单独建项。"""
    # “看完视频后交报告”只交报告，反过来亦然。被动句和中文把字句的交付物可在动作前。
    action = SUBMIT.search(request)
    separate = bool(
        re.search(r"\bseparately\b|另行|单独", request, re.I)
        or (action and SUBMIT.search(request, action.end()))
    )
    if action:
        after = request[action.end() :]
        if PROJECT_VIDEO.search(after) or PROJECT_REPORT.search(after):
            request = after
    video = PROJECT_VIDEO.search(request)
    paper = PROJECT_REPORT.search(request)
    # 单份视频可要求以压缩包格式提交，整包交付则保持项目入口。
    if (
        not separate
        and re.search(r"\b(?:zip|archive)\b|压缩包", request, re.I)
        and (
            (video and paper)
            or not re.search(r"\bas (?:a |an )?(?:zip|archive)\b|打包成", request, re.I)
        )
    ):
        return []
    if video and paper:
        first, second = sorted((video, paper), key=lambda m: m.start())
        middle = request[first.end() : second.start()]
        if not separate and not re.fullmatch(
            r"[\s,，、]*(?:and|&|和|与|及)\s*(?:(?:the|your)\s+)?", middle, re.I
        ):
            return [f"{scope} · 视频提交" if first is video else f"{scope} · {paper[0]}"]
    labels = []
    if video:
        labels.append(f"{scope} · 视频提交")
    if paper:
        labels.append(f"{scope} · {paper[0]}")
    return labels


def _assignment_labels(line: str, previous: str, title: str) -> list[str]:
    """同句的明确入口或编号优先。仅在本句缺少名称时才向前寻找小节或公告标题。"""
    if links := _ASSIGNMENT_LINK.findall(line):
        return [name.strip() for name in links]

    # 截止时间后的扣分说明可能再提到报告等名称，不能用它取代前一行的提交入口。
    lead = re.split(r"(?<=\.)\s+(?!\d)|[。；;]", line, maxsplit=1)[0]
    if CLOSING_RE.search(lead):
        line = lead

    # “请提交视频”与“截止时间”可分行，但不可复用前一条已带日期的入口。
    request = line
    if not (
        SUBMIT.search(line)
        or TASK_NUMBER.search(line)
        or PROJECT_VIDEO.search(line)
        or PROJECT_REPORT.search(line)
    ):
        if links := _ASSIGNMENT_LINK.findall(previous):
            return [name.strip() for name in links]
        request = previous
    elif _ASSIGNMENT_LINK.search(previous):
        previous = ""

    for source in dict.fromkeys((line, previous, title)):
        if not source or ADMIN_DEADLINE.search(source):
            continue
        if names := _numbered_tasks(source):
            result = []
            for name in names:
                parts = _project_labels(name, request) if "project" in name.casefold() else []
                result.extend(parts or [name])
            return result
        if (
            source == title
            and (scope := PROJECT_SCOPE.search(title))
            and (not PAPER_RE.search(title) or PROJECT_VIDEO.search(request))
            and (labels := _project_labels(scope[0], request))
        ):
            return labels

    for source in (title, line, previous):
        if ADMIN_DEADLINE.search(source):
            continue
        if (match := _ASSIGNMENT_TOPIC_RE.search(source)) and (
            label := _clean_assignment_label(match.group(0))
        ):
            return [label]
        if match := PAPER_RE.search(source):
            return [match[0]]
        if match := re.fullmatch(
            r"(论文|报告|paper|essay|report)(?:提交(?:通知|要求)?| submission)?", source, re.I
        ):
            return [match[1]]
    return []


def plain_announcement_text(text: str) -> str:
    """公告证据只保留可读文本，不传递链接里的临时参数。"""
    plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text).replace("**", "")
    plain = re.sub(r"(?:https?://|/webapps/|/bbcswebdav/)\S+", "", plain, flags=re.I)
    return plain.strip()


def _notice_context(title: str) -> str | None:
    """资料标题不能把题面原有期限变为待办，也不能挡住另一份作业的发布。"""
    ref = _REFERENCE_TITLE.search(title)
    if not ref or (is_student_request(title) and OWN_SOLUTION.search(title)):
        return title
    # 保留明确的交付小节。不要让第一份已发布答案的作业给下一份作业命名。
    if section := re.search(r"(?:\band\b|[&、，]|以及|及|与)\s*(.+)$", title[ref.end() :], re.I):
        subject = section[1]
        if ASSIGNMENT_NUMBERED_RE.search(subject) or re.search(
            r"\bsubmission\b|提交(?:要求|方式|时间|说明)", subject, re.I
        ):
            return subject if ASSIGNMENT_NUMBERED_RE.search(subject) else title
    if re.search(r"\bsubmission template\b|提交模板", title, re.I):
        return title
    return None


def _notice_clauses(title: str, lines: list[str], reference: date) -> list[str]:
    """免交和示例不提供日期。仅豁免特定副本时，保留前一句独立的必交要求。"""
    parts: list[str] = []
    waiver = ""
    for line in [title, *lines]:
        # 带引号的入口只约束本句。后一句若单写截止时间，仍可从上一句取回名称。
        sentences = (
            re.split(r"(?<=\.)\s+(?!\d)|(?<=[。；;])\s*", line)
            if _ASSIGNMENT_LINK.search(line)
            else [line]
        )
        for part in (
            part for sentence in sentences for part in deadline_clauses(sentence, reference)
        ):
            if not excluded_notice(part):
                if waiver and independent_requirement(part, waiver):
                    # 允许“免交纸质版。PDF due ...”，不允许将同一份免交件重新激活。
                    parts.pop()
                elif (
                    waiver
                    and SUBMIT.search(waiver)
                    and CLOSING_RE.search(part)
                    and not is_student_request(part)
                    and not re.match(r"(?:is|are|will be)\s+(?:now\s+)?due\b", part, re.I)
                ):
                    # 即使复述完整标题，也不能靠同一免交件的日期重新生成待办。
                    waiver = ""
                    continue
                waiver = ""
                parts.append(part)
                continue
            waiver = part if NEGATED.search(part) else ""
            if (
                parts
                and waiver
                and different_copy(parts[-1], part)
                and is_student_request(parts[-1])
                and not find_dates(parts[-1], reference)
                and not ASSIGNMENT_NUMBERED_RE.search(part)
            ):
                waiver = ""
                continue
            parts.append("。")
    return parts


def extract_assignment_deadlines(
    title: str, body: str, reference: date
) -> Iterator[tuple[str | None, DeadlineEvidence]]:
    """从正文或标题中抽取明确的作业截止时间和依据。"""
    previous = ""
    original = plain_announcement_text(title)
    heading = _notice_context(original)
    # 资料公告中可以另行发布新编号作业。即使存在新编号，也不复活原题引用的旧日期。
    source = ASSIGNMENT_NUMBERED_RE.search(original) if heading != original else None
    if heading is None and not source:
        return
    title = heading or ""
    # 同一公告可逐句发布多份作业或交付要求，保留日期缩写。
    lines = re.split(
        r"\n+|(?<=[.;])\s+(?=(?:homework|hw|assignment|(?:final )?project|lab)\s*(?:#?\d|part\b))",
        plain_announcement_text(body),
        flags=re.I,
    )
    deadline_list = bool(DEADLINE_LIST_HEADING.search(title))
    excerpts: dict[str, str] = {}
    if deadline_list:
        for line in lines:
            if not DEADLINE_LIST_ITEM.match(line):
                continue
            # 无日期的后续入口说明仍留在原文中，但不得参与时间解析。
            parts = list(deadline_clauses(line, reference))
            if (
                len(parts) == 2
                and TEACHER_UPLOAD.search(parts[1])
                and not (find_dates(parts[1], reference) or extract_times(parts[1]))
            ):
                excerpts[parts[0]] = line.strip()[:320]
    clauses = _notice_clauses(title, lines, reference)
    for text in deadline_groups(clauses, reference, split_tasks=True):
        context, previous = previous, text
        if ADMIN_DEADLINE.search(text) or text == "。":
            continue
        if source:
            task = ASSIGNMENT_NUMBERED_RE.search(text) or ASSIGNMENT_NUMBERED_RE.search(context)
            if (not task and not title) or (task and task[0].casefold() == source[0].casefold()):
                continue
        if ADMIN_DEADLINE.search(context) and not WORK_OBJECT_RE.search(text):
            continue
        if context == "。" and not (
            SUBMIT.search(text)
            or ASSIGNMENT_NUMBERED_RE.search(text)
            or PAPER_RE.search(text)
            or re.match(r"(?:is|are|will be)\s+(?:now\s+)?due\b", text, re.I)
        ):
            continue
        shared = bool(
            SHARED_TASK.match(text) and ACTION.search(context) and find_dates(context, reference)
        )
        for stamp in deadline_stamps(text, reference, deadline_list=deadline_list, shared=shared):
            if text in excerpts:
                stamp = replace(stamp, text=excerpts[text])
            section = "" if find_dates(context, reference) else context
            if labels := _assignment_labels(text, section, title):
                for label in labels:
                    yield label, stamp
                continue
            # “请上传代码”和“截止时间”可以分两行写。没有明确名称时，
            # 须有交付动作和对象，不能仅凭 Reminder 和一行日期产生待办。
            request = text
            if (
                not SUBMIT.search(text)
                and CLOSING_RE.search(text)
                and not find_dates(context, reference)
            ):
                request = f"{context} {text}".strip()
            if SUBMIT.search(request) and _UNNAMED_WORK.search(request):
                if request != text:
                    stamp = replace(stamp, text=f"{context[:100]} {stamp.text}")
                yield None, stamp


def clean_announcement_text(value: str) -> str:
    """归一文本：压缩行尾空白，但保留段落和列表产生的换行。"""
    text = value.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
