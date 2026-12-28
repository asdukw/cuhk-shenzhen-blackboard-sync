"""从单个课程内容条目提取作业。保留原文依据，不访问提交链接。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date

from bb_sync.blackboard.models import BASE, ContentEntry, Course, DeadlineEvidence, DueItem
from bb_sync.blackboard.scraper import (
    _CLOCK_LINE,
    _DATE_CHANGE_RE,
    _deadline_clauses,
    _deadline_groups,
    _deadline_stamps,
    _excluded_notice,
    _month_number,
)
from bb_sync.core.deadline_time import (
    MISSING_DATE,
    align_years,
    content_day,
    content_year,
    resolve_deadline,
)
from bb_sync.core.submission import (
    ACTION,
    EXTENSION,
    NEGATED,
    independent_requirement,
    is_student_request,
    withdraws_copy,
)

_TASK = re.compile(
    r"论文|作业|报告|课程设计|项目|实验任务|练习|"
    r"\b(?:assignment|homework|hw|project|problem\s+set|pset|essay|paper|report|task)s?(?:\d+)?\b",
    re.I,
)
_REFERENCE = re.compile(
    r"参考答案|习题解答|参考解答|答案发布|样例|范例|示例|模板|往年|课件|讲义|(?:上传|提交)教程|"
    r"\b(?:solutions?|answers?|samples?|examples?|templates?|lecture notes|past papers?|"
    r"how to (?:upload|submit)|(?:upload|submission) tutorial)\b",
    re.I,
)
_SLIDES = re.compile(r"\bslides?\b|幻灯片", re.I)
_SLIDE_DELIVERY = re.compile(
    r"\b(?:submit|upload|hand in|turn in)\b.{0,60}\bslides?\b|"
    r"\bslides?\s+(?:must|should) be (?:submitted|uploaded)\b|"
    r"(?:上传|提交|上交).{0,30}幻灯片|幻灯片.{0,30}(?:上传|提交|上交)",
    re.I,
)
_SECTION_NUMBER = re.compile(
    r"^(?:[一二三四五六七八九十百\d]+[、.．）)]|[（(][一二三四五六七八九十百\d]+[）)])\s*"
)
_REFERENCE_HEADING = re.compile(
    r"(?:参考文献|References|(?:论文)?选题(?:列表|参考)?|附录(?:[（(一二三四五六七八九十\d：:].*)?|"
    r"Appendix(?: [A-Z\d])?(?:\s*[:：–-].*)?)\s*[:：]?",
    re.I,
)
_SUBMISSION_HEADING = re.compile(
    r"^(?:提交(?:要求|安排|说明|时间|方式)|(?:提交)?截止(?:日期|时间)?|"
    r"submission(?: instructions| requirements| details| deadline)?|deadline|due date)\s*(?:[:：]|$)"
    rf"|^{EXTENSION}",
    re.I,
)
_DELIVERY = re.compile(r"纸质|纸本|电子版|(?:hard|soft|digital|paper) cop(?:y|ies)", re.I)
_TEMPLATE = re.compile(r"\bsubmission template\b|提交模板", re.I)
_DEADLINE = re.compile(r"截止|\b(?:due(?!\s+to\b)|deadline)\b", re.I)
_REQUIREMENT = re.compile(
    r"参考文献(?:须|应|需要|采用)|\breferences (?:must|should)\b|"
    r"\d+\s*(?:字|页|words?|pages?)|word\s*文档|姓名和学号|复制比|查重率|"
    r"(?:成绩|评分|分数).{0,20}(?:依据|为准)|"
    r"(?:人工智能|\bAI\b).{0,35}(?:禁止|违规)|(?:禁止|不得).{0,20}(?:人工智能|AI)|"
    r"\b(?:pdf|docx?|latex|word document|zip|source code)\b",
    re.I,
)
# BB 把附件名和大小也放在正文中，不能把一行文件名当作提交格式。
_ATTACHMENT = re.compile(
    r".+\.(?:pdf|docx?|zip|pptx?|xlsx?|tex)(?:\s*\(\s*[\d.,]+\s*[kmgt]?b\s*\))?",
    re.I,
)
# 范围两端常共用年月。先识别范围，避免只把末日或首日当作个人截止日。
_CN_RANGE = re.compile(
    r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?\s*(?:至|到|[-—–~～])\s*"
    r"(?:(\d{4})\s*年\s*)?(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*[日号]"
)
_EN_RANGE = re.compile(
    r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\s*"
    r"(?:to|[-–—])\s*(?:([A-Za-z]{3,9})\.?\s+)?"
    r"(\d{1,2})(?:st|nd|rd|th)?(?![\d:：])(?:\s*,?\s*(\d{4})(?!\d))?",
    re.I,
)
_RELATIVE = re.compile(r"第\s*\d+\s*周|上课时|另行通知|待定|\b(?:week\s+\d+|TBA|TBD)\b", re.I)


def _provider(entry: ContentEntry) -> str:
    # contentWrapper.jsp 也用于普通课程资料，不能只看 URL。
    path = entry.href.removeprefix(BASE).partition("?")[0]
    if path == "/webapps/assignment/uploadAssignment":
        return "blackboard"
    if re.search(r"\bveriguide\s+assignment\b", entry.icon_alt, re.I) or (
        path == "/webapps/blackboard/content/contentWrapper.jsp"
        and re.search("veriguide", entry.title, re.I)
        and ACTION.search(entry.title)
    ):
        return "veriguide"
    return "content"


def _mixed_title(title: str) -> bool:
    """保留资料之外还明确公布另一份作业或提交要求的标题。"""
    if _TEMPLATE.search(title):
        return True
    return any(
        not _REFERENCE.search(part) and (_TASK.search(part) or ACTION.search(part))
        for part in re.split(r"[和与及&]|\band\b", title, flags=re.I)
    )


def _lines(entry: ContentEntry) -> list[str]:
    """保留段落内的语义关系，跳过选题与参考文献中的示例日期。"""
    result = []
    in_references = False
    # 先判断整行是否为新章节，避免把英文文献作者后面的句点误当成段落结束。
    chunks = re.split(r"([\r\n。；;]+)", entry.body_text)
    for index in range(0, len(chunks), 2):
        line = " ".join(chunks[index].split())
        # 单独成行的时刻可补全上行，但不能跨过前句结尾的句号或分号。
        if index and re.search(r"[。；;]", chunks[index - 1]) and _CLOCK_LINE.fullmatch(line):
            result.append("。")
        heading = _SECTION_NUMBER.sub("", line)
        if _REFERENCE_HEADING.fullmatch(heading):
            in_references = True
            continue
        if _SUBMISSION_HEADING.match(heading):
            in_references = False
            line = heading
        elif in_references:
            continue
        elif re.match(r"^\d+、", line):
            line = heading
        if _ATTACHMENT.fullmatch(line) and not _is_action(line):
            continue
        if not line or line == entry.title:
            continue
        for sentence in re.split(r"(?<=\.)(?<!e\.g\.)(?<!i\.e\.)\s+(?=[A-Z])", line):
            for part in _deadline_clauses(sentence):
                if result and withdraws_copy(result[-1], part):
                    result.pop()
                result.append(part)
    return result


def _is_action(line: str) -> bool:
    # “Submission template available on …” 只说明模板何时发布。
    if _TEMPLATE.search(line) and not (is_student_request(line) or _DEADLINE.search(line)):
        return False
    return bool(ACTION.search(line) and not _excluded_notice(line))


_CORRECTED_DUE = re.compile(r"(?:is|are|will be) (?:now )?due\b", re.I)


def _specific_request(line: str) -> bool:
    """允许明确的交付对象或“not due … but is due …”，孤立的 Deadline 不足以推翻免交。"""
    return bool(
        is_student_request(line)
        or _DELIVERY.search(line)
        or _CORRECTED_DUE.match(line)
        or (_TASK.search(line) and _DEADLINE.search(line))
    )


def _effective_clauses(parts: list[str]) -> list[str]:
    """按交付对象过滤免交后的期限。保留句间隔断，避免跳过免交句连接前后日期。"""
    excluded = required = False
    for index, part in enumerate(parts):
        if not _is_action(part):
            if ACTION.search(part) and _excluded_notice(part):
                excluded = True
            continue
        previous = parts[index - 1] if index else ""
        if NEGATED.search(previous) and not (
            is_student_request(part) or _CORRECTED_DUE.match(part)
        ):
            if independent_requirement(part, previous):
                required = True
            elif not (
                # “Upload the PDF. No hard copy submission. Deadline: …” 的日期仍属于 PDF。
                index > 1
                and _DEADLINE.match(part)
                and not re.search(r"\bfor\b", part, re.I)
                and is_student_request(parts[index - 2])
                and independent_requirement(parts[index - 2], previous)
            ):
                parts[index] = "。"
                continue
        if _specific_request(part):
            required = True
    if excluded and not required:
        # 原生入口仍须保留字数、文件格式等独立要求。
        return ["。" if _is_action(s) else s for s in parts]
    return parts


@dataclass(frozen=True)
class _Window:
    """识别到区间但日期无效时，保留原文，不把其中一端当作单日截止。"""

    days: tuple[date, date] | None
    text: str
    year_inferred: bool


def _content_window(line: str, reference: date, course_title: str) -> _Window | None:
    """一个明示年份可由区间两端共用。跨年时从写明年份的一端向另一端推算。"""
    if match := _CN_RANGE.search(line):
        y, m, d, y2, m2, d2 = match.groups()
        month = int(m)
        end_month = int(m2 or m)
    else:
        for match in _EN_RANGE.finditer(line):
            m, d, y, m2, d2, y2 = match.groups()
            month = _month_number(m)
            end_month = _month_number(m2 or m)
            if month and end_month:
                break
        else:
            return None
    rollover = month == 12 and end_month == 1
    if y:
        year = int(y)
    elif y2:
        year = int(y2) - rollover
    else:
        year = content_year(course_title, reference, month)
    end_year = int(y2) if y2 else year + rollover
    try:
        start = date(year, month, int(d))
        end = date(end_year, end_month, int(d2))
    except ValueError:
        return _Window(None, line[:160], False)
    return _Window((start, end) if start <= end else None, line[:160], not (y or y2))


def _timing(
    lines: list[str], reference: date, course_title: str, source_url: str
) -> tuple[tuple[DeadlineEvidence, ...], _Window | None, str, str]:
    """只在提交语境里找时间。日期不确定时保留原句，交由用户核对。"""
    candidates: list[DeadlineEvidence] = []
    windows: dict[tuple[date, date], _Window] = {}
    fallback = ""
    # 免交和示例句不能参与改期推断，也不能让两边的句子相互承接。
    parts = ["。" if _excluded_notice(s) else s for s in lines]
    for line in _deadline_groups(parts, reference):
        if not _is_action(line):
            if not fallback and _RELATIVE.search(line) and len(line) <= 48:
                fallback = line
            continue
        if _RELATIVE.search(line):
            fallback = line[:160]
        if not _DATE_CHANGE_RE.search(line) and (
            span := _content_window(line, reference, course_title)
        ):
            if span.days and (span.days not in windows or not span.year_inferred):
                windows[span.days] = span
            fallback = span.text
            continue
        for stamp in _deadline_stamps(line, reference, source="content", source_url=source_url):
            if stamp.year_inferred and stamp.day:
                stamp = replace(stamp, day=content_day(course_title, reference, stamp.day))
            candidates.append(stamp)

    # 只合并同日同时刻的重复说明。保留每个独立交付时间的原句，不从改期前的文字再取时刻。
    stamps: dict[tuple[date | None, str, str], DeadlineEvidence] = {}
    for stamp in align_years(tuple(candidates)):
        # 未识别的时刻保留各自原文，不能与同日仅有日期的证据合并。
        key = stamp.day, stamp.time, stamp.text if stamp.clock_unparsed else ""
        if key not in stamps or (stamps[key].year_inferred and not stamp.year_inferred):
            stamps[key] = stamp
    records = tuple(stamps.values())
    if windows and (len(windows) > 1 or records):
        texts = dict.fromkeys([*(e.text for e in records), *(w.text for w in windows.values())])
        return (), None, " / ".join(texts)[:260], "正文有多个提交日期，请核对"
    if windows:
        window = next(iter(windows.values()))
        note = "请核对个人适用的提交日期"
        if window.year_inferred:
            note = "原文未注明年份，" + note
        return (), window, window.text, note
    if records:
        return records, None, " / ".join(dict.fromkeys(e.text for e in records))[:280], ""
    return (), None, fallback, MISSING_DATE


def saved_content_deadlines(text: str, reference: date) -> tuple[DeadlineEvidence, ...]:
    """旧清单用斜线拼接原句，按与正文相同的规则区分提交日期和背景日期。"""
    records, _, _, _ = _timing(text.split(" / "), reference, "", "")
    return records


def _details(lines: list[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """保留原句中的交付顺序和限制，不从出现的文件格式推测提交渠道。"""
    delivery = []
    rules = []
    for line in lines:
        if _excluded_notice(line):
            continue
        if _is_action(line) and _DELIVERY.search(line):
            delivery.append(line[:160])
        # 格式要求常以逗号列举文件或补充条件，按完整句保留，避免产生片段。
        if _REQUIREMENT.search(line):
            if re.search(r"\bdownload\b|下载", line, re.I) and not _is_action(line):
                continue
            rules.append(line if len(line) <= 280 else line[:279] + "…")
    # 在提交纸质版前上传电子版的原句放在纸质版提交时间前。
    delivery.sort(key=lambda t: not re.search(r"(?:纸质|纸本).{0,10}前.{0,22}电子版", t))
    return tuple(dict.fromkeys(delivery))[:4], tuple(dict.fromkeys(rules))[:7]


def parse_content_tasks(
    entries: list[ContentEntry], course: Course, *, today: date | None = None
) -> list[DueItem]:
    """每个内容条目最多生成一项作业，保留过期、日期未知和需核对的任务。"""
    reference = today or date.today()
    items: list[DueItem] = []
    seen: set[str] = set()
    for entry in entries:
        if entry.course_id != course.bb_id or entry.content_id in seen:
            continue
        provider = _provider(entry)
        headings = list(_deadline_clauses(entry.title))
        candidates = _effective_clauses([*headings, *_lines(entry)])
        lines = candidates[len(headings) :]
        actions = [s for s in candidates if _is_action(s)]
        reasons = []
        if provider == "content":
            if not actions:
                continue
            if _REFERENCE.search(entry.title) and not (
                _mixed_title(entry.title)
                and any(_is_action(s) and _specific_request(s) for s in lines)
            ):
                continue
            # 幻灯片也可能是学生需要交的作业。仅有课件标题或顺带提到日期不够。
            if _SLIDES.search(entry.title) and not any(_SLIDE_DELIVERY.search(s) for s in actions):
                continue
            if NEGATED.search(entry.title) and not _DELIVERY.search(entry.title):
                reasons.append("标题含免交说明，请核对正文中的提交要求")
            if not (_TASK.search(entry.title) or any(_TASK.search(s) for s in actions)):
                if not any(is_student_request(s) for s in actions):
                    continue
                reasons.append("请核对提交要求是否为作业")

        title = entry.title.strip()
        if course.code:
            title = re.sub(
                rf"^{re.escape(course.code)}(?![a-z0-9])[\s:：_-]*", "", title, flags=re.I
            )
        title = (
            re.sub(r"(?:\s+[-_]\s*|[：:]\s*)?提交入口$", "", title).strip()
            or entry.title
            or "未命名作业"
        )
        records, window, due_text, note = _timing(
            candidates, reference, course.title, entry.source_url
        )
        if note:
            reasons.append(note)
        delivery, rules = _details(lines)
        evidence = [entry.title[:160], due_text, *(s[:160] for s in actions[:2])]
        task = DueItem(
            course_id=course.bb_id,
            course_code=course.code,
            course_title=course.title,
            title=title,
            due_date=records[0].day if records else None,
            due_text=due_text,
            content_due_text=due_text,
            deadline_evidence=records,
            kind="assignment",
            source_url=entry.source_url,
            content_id=entry.content_id,
            provider=provider,
            sources=("content",),
            due_window=window.days if window else None,
            window_year_inferred=window.year_inferred if window else False,
            deliverables=delivery,
            requirements=rules,
            review_reasons=tuple(reasons),
            evidence=tuple(dict.fromkeys(filter(None, evidence))),
        )
        items.append(resolve_deadline(task))
        if entry.content_id:
            seen.add(entry.content_id)
    return items
