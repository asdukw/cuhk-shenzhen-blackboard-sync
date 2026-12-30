"""公告和课程正文共用的交付动作及免交表达。"""

from __future__ import annotations

import re

from bb_sync.core.project import PROJECT_STAGE

SUBMIT = re.compile(
    r"提交|上交|交稿|交至|交到|上传|须交|需交|前交(?=电子|纸质|作业|论文|报告)|"
    r"\b(?:submit|upload|hand in|turn in|(?:must|should) be (?:submitted|uploaded))\b",
    re.I,
)
# 仅接受宣告新期限的标题。申请延期、拒绝延期和单独发布规则都不能改写日期。
EXTENSION = (
    r"(?<!\bno )\b(?:submission )?deadline extension\s*"
    r"(?:[:：]\s*(?:from\b[^;；。\n]{1,64}?\b(?:to|until)\s+)?|(?:to|until)\s+)"
    r"(?=$|\d|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d|TBD\b|TBA\b)"
)
# 发布成绩或反馈的钟点不能参与作业时间核对。
RESULT_RELEASE = re.compile(
    r"\b(?:results?|grades?|scores?|marks?|feedback)\s+(?:will|are|is|was|were|at|to be|have|has)\b"
    r"|\b(?:post|publish|release|announce|return)\s+(?:(?:the|your)\s+)?(?:results?|grades?|scores?|marks?|feedback)\b"
    r"|[，,]\s*(?:成绩|分数|评分结果|反馈)",
    re.I,
)
ACTION = re.compile(
    SUBMIT.pattern
    + "|"
    + EXTENSION
    + r"|截止|\b(?:deadline(?!\s+extensions?\b)|due(?!\s+to\b)|submission)\b",
    re.I,
)
NEGATED = re.compile(
    r"(?:无需|无须|不必|不需要|不要求|不用|禁止|请勿|不得)(?:再|另行|单独)?"
    r"(?:(?:在|于)[^，,。]{1,32}?前)?(?:通过[^，,。]{1,24}?)?"
    r"(?:提交|上交|上传|交?(?:纸质版|电子版)|交(?:作业|论文|报告))|"
    r"\b(?:no (?:hard copy |soft copy )?(?:submission|deadline(?!\s+extensions?\b))|"
    r"not due(?!\s+until\b)|"
    r"submission(?: of [\w -]{1,36})? is (?:optional|not required)|"
    r"(?:(?:do not|don['’]t)(?: need to| have to)?|need not|not required to|no need to)"
    r" (?:submit|upload|hand in|turn in))\b",
    re.I,
)
# “and should upload”开启另一项要求，“or upload”仍受前面免交词的约束。
CLAUSE_BREAK = (
    r"[，,](?!\s*(?:or\b|或|\d{4}\b|(?:at\s+)?\d{1,2}[:：]))\s*|但(?:是)?|\s+but\s+"
    r"|\s+and\s+(?=(?:do not|don['’]t|no need to)\s+(?:submit|upload|hand in|turn in)\b)"
    r"|\s+and\s+(?=(?:(?:you|students)\s+)?(?:please|must|should|need to|have to)\s+"
    r"(?:submit|upload|hand in|turn in)\b)"
)
EXAMPLE = re.compile(r"^(?:例如|示例|样例|举例|(?:for )?example\b|e\.g\.|how to submit\b)", re.I)

_STUDENT_REQUEST = re.compile(
    r"^(?:submit|upload|hand in|turn in)\b|"
    r"\b(?:please|must|should|need to|have to|required to|you can|you may)\s+"
    r"(?:submit|upload|hand in|turn in)\b|"
    r"\b(?:must|should) be (?:submitted|uploaded)\b|"
    r"\b(?:submit|upload|hand in|turn in) your\b|"
    r"(?:请|需|须|应|务必).{0,40}(?:提交|上交|上传|前交)",
    re.I,
)


def is_student_request(text: str) -> bool:
    """在已经拆分的单个分句中识别交付指令，不能仅凭截止词认定学生需提交。"""
    return bool(
        not NEGATED.search(text) and not EXAMPLE.search(text) and _STUDENT_REQUEST.search(text)
    )


# tutorial 可以是交作业的场合，只有报名、预约等事务本身才需要排除。
ADMIN_DEADLINE = re.compile(
    r"\b(?:bookings?|to book|workstations?|equipment|reserve|reservations?|tentative|"
    r"tutorial (?:attendance|slots?|requests?)|"
    r"registration|register|team formation|sign[- ]?up|CTE|teaching evaluation)\b"
    r"|预约|报名|暂定|评教|设备申请|申请设备",
    re.I,
)

#: 公告里的作业 / 项目名（带编号）：HW4、Assignment 2、Problem Set 3。
ASSIGNMENT_NUMBERED_RE = re.compile(
    r"\b(?:homework|hw|assignment|project|lab|problem\s+set|pset)"
    r"\s*(?:assignment\s*)?#?\s*\d{1,2}(?:[ \t]*[-–—][ \t]*\d{1,2})?\b",
    re.IGNORECASE,
)

# 仅在明确的编号边界处截断，“作业一般……”中的“一”不是编号。
TASK_NUMBER = re.compile(
    rf"{PROJECT_STAGE.pattern}|{ASSIGNMENT_NUMBERED_RE.pattern}"
    + r"|作业[ \t]*(?:[一二三四五六七八九十]{1,3}|\d{1,2})(?=$|[\s,，、。:：和与及截须需])",
    re.I,
)
WORK_OBJECT_RE = re.compile(
    r"\b(?:assignment|homework|hw|lab|problem set|project|pset|report|paper|slides?|code|zip|"
    r"submission deadline|files?|deliverables?)\d*\b"
    r"|作业|论文|报告|代码",
    re.I,
)
# 独立的论文或报告标题可以充当作业名。仅有通用提交要求时另列候选。
PAPER_RE = re.compile(
    r"\b(?:final|term|midterm|research|course|project|lab|group|individual)\s+"
    r"(?:project\s+)?(?:paper|essay|report)\b"
    r"|(?:期末|期中|课程|学期|小组|个人|研究|实验|项目)(?:课程)?(?:论文|报告)",
    re.I,
)
PROJECT_VIDEO = re.compile(
    r"\b(?:(?:introduct(?:ion|ory)|demo|presentation|project) )?video(?: demo)?\b|(?:项目)?视频",
    re.I,
)
PROJECT_REPORT = re.compile(PAPER_RE.pattern + r"|\breport\b|报告", re.I)
# 并列的不同作业或交付物有各自的日期时，后半句可省略前半句的提交动作。
SHARED_TASK = re.compile(
    rf"\s*and\s+(?:(?:the|your)\s+)?(?:{TASK_NUMBER.pattern}|{PROJECT_VIDEO.pattern}|"
    rf"{PROJECT_REPORT.pattern})\s+(?:by|on|before)\s+",
    re.I,
)

REFERENCE_NOTICE = re.compile(
    r"^(?:the )?(?:sample|reference) (?:answers?|solutions?)\b"
    r"|\b(?:for example|how to (?:upload|submit)|solutions? (?:to|for)|"
    r"(?:assignment|homework|hw|lab)\s*\d+ solutions?)\b"
    r"|^(?:答案发布|习题解答|参考解答|参考答案)|(?:例如|示例|样例)\s*[:：]",
    re.I,
)
TEACHER_UPLOAD = re.compile(
    r"\b(?:I|we|instructors?|teachers?|TAs?)\s+(?:(?:will|shall|can|may|plan to)\s+)?"
    r"(?:upload|(?:post|share|release|publish|send)\b.{0,45}\b(?:link|portal|solutions?|answers?|templates?))\b"
    r"|\b(?:submission|upload) (?:link|portal|template)\s+(?:(?:that|which)\s+)?(?:(?:is|was|will be|has been)\s+)?"
    r"(?:posted|shared|released|available|published|uploaded)\b"
    r"|\bdownload\s+(?:the |a )?(?:submission |upload )?templates?\b|下载(?:提交)?模板"
    r"|(?:教师|老师|助教|我们).{0,32}(?:上传|发布|提供|发送).{0,12}(?:讲义|课件|资料|答案|解答|链接|入口|模板)"
    r"|(?:上传|提交)(?:链接|入口).{0,18}(?:发布|提供|发送)",
    re.I,
)
# 申请延期的期限不代表教师已给出新的交付日期。
NON_DELIVERY = re.compile(
    TEACHER_UPLOAD.pattern
    + r"|\b(?:requests?(?: for)?|apply for|application for|registration|denied)\s+"
    r"(?:an? |the )?(?:submission )?deadline extensions?\b"
    r"|\b(?:submission )?deadline extensions?\s+(?:requests?|applications?)\b",
    re.I,
)
OWN_SOLUTION = re.compile(
    r"\b(?:submit|upload|hand in|turn in)\s+(?:your|their)\s+(?:own\s+)?"
    r"(?:(?:assignment|homework|hw|lab)\s*\d+\s+)?(?:solutions?|answers?)\b"
    r"|(?:提交|上传)(?:自己|个人)的?(?:答案|解答)",
    re.I,
)

# 学生经已发布的入口提交时，发布说明只是修饰语。它本身的日期不能成为交付时间。
_CHANNEL_NOTE = re.compile(
    r"\b(?:via|using|through|at|to)\s+(?:the\s+)?(?:submission|upload) (?:link|portal)\s+"
    r"(?:(?:that|which)\s+(?:is|was|has been)\s+)?(?:posted|shared|released|published|uploaded|available)\b"
    r".*?(?=\b(?:by|before|until|due|deadline|no later than)\b|[;；。]|(?<=\.)\s+(?!\d)|$)"
    r"|(?:通过|使用)(?:(?:老师|教师|助教|我们)(?:已)?(?:发布|提供|发送)的(?:提交|上传)(?:链接|入口)"
    r"|(?:已)?(?:发布|提供)的(?:提交|上传)(?:链接|入口))",
    re.I,
)


def without_channel(text: str) -> str:
    """留下原文位置，便于后续从原句提取依据。"""
    if not TEACHER_UPLOAD.search(text) or not is_student_request(text):
        return text
    return _CHANNEL_NOTE.sub(lambda m: " " * len(m[0]), text)


_PRINTED_COPY = re.compile(r"\b(?:hard|printed|paper) cop(?:y|ies)\b|纸质版", re.I)
_DIGITAL_COPY = re.compile(
    r"\b(?:pdf|soft cop(?:y|ies)|digital cop(?:y|ies)|electronic copy)\b|电子版", re.I
)


def different_copy(request: str, waiver: str) -> bool:
    """保留另一种副本的要求。提交动作相同、或两种副本都免交时不能承接日期。"""
    return any(
        required.search(request) and not required.search(waiver) and waived.search(waiver)
        for required, waived in ((_DIGITAL_COPY, _PRINTED_COPY), (_PRINTED_COPY, _DIGITAL_COPY))
    )


def withdraws_copy(request: str, waiver: str) -> bool:
    """同一种副本紧接着被免交，原命令不能再承接日期。"""
    return bool(
        NEGATED.search(waiver)
        and is_student_request(request)
        and any(p.search(request) and p.search(waiver) for p in (_PRINTED_COPY, _DIGITAL_COPY))
        and not different_copy(request, waiver)
    )


# 只判断免交与新要求是否指向不同对象，不按这些短名称合并任务。
_DELIVERABLES = {
    "printed": _PRINTED_COPY,
    "digital": _DIGITAL_COPY,
    "paper": re.compile(r"\b(?:papers?(?! cop(?:y|ies))|essays?|reports?)\b|论文|报告", re.I),
    "video": re.compile(r"\bvideos?\b|视频", re.I),
    "slides": re.compile(r"\bslides?\b|幻灯片", re.I),
    "code": re.compile(r"\bcode\b|代码", re.I),
}
_NAMED_WORK = re.compile(
    r"\b(?:assignment|homework|hw|lab|project|problem\s+set)\s*#?\s*\d+\b|作业\s*[一二三四五六七八九十\d]+",
    re.I,
)


def _subjects(text: str) -> set[str]:
    kinds = {name for name, pattern in _DELIVERABLES.items() if pattern.search(text)}
    kinds.update(re.sub(r"[\s#]", "", n.casefold()) for n in _NAMED_WORK.findall(text))
    return kinds


def independent_requirement(request: str, waiver: str) -> bool:
    """只免交指定的副本或交付物时，另一份明确要求仍可使用自己的日期。"""
    if not NEGATED.search(waiver) or NEGATED.search(request) or not ACTION.search(request):
        return False
    waived = _subjects(waiver)
    required = _subjects(request)
    if not waived or not required:
        return False
    # “免交论文纸质版”只限定副本，不能再使用纸质版的日期。
    copies = {"printed", "digital"}
    if waived & copies:
        return not required & waived & (copies | {"video", "slides", "code"})
    return waived.isdisjoint(required)
