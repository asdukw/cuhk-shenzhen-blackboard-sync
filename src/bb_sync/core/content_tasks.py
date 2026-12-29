"""从单个课程内容条目提取作业。保留原文依据，不访问提交链接。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date

from bb_sync.blackboard.announcements import (
    _CHANGE_PREFIX_RE,
    _CLOCK_LINE,
    _DATE_CHANGE_RE,
    _OPENING_RE,
    _deadline_clauses,
    _deadline_fragments,
    _deadline_groups,
    _deadline_stamps,
    _excluded_notice,
    _find_dated_parts,
    _month_number,
)
from bb_sync.blackboard.models import (
    BASE,
    ContentEntry,
    ContentSnapshot,
    ContentStep,
    Course,
    DeadlineEvidence,
    DueItem,
)
from bb_sync.core.deadline_time import (
    MISSING_DATE,
    align_years,
    content_day,
    content_year,
    extract_times,
    resolve_deadline,
)
from bb_sync.core.due import content_task_title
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
_DELIVERY = re.compile(
    r"(?P<printed>纸质版?|纸本|(?:hard|paper|printed) cop(?:y|ies))|"
    r"电子版|(?:soft|digital|electronic) cop(?:y|ies)",
    re.I,
)
_LIMITS = {
    "字数": re.compile(r"\d(?:\s*[-–])?\s*(?:字|words?\b)", re.I),
    "页数": re.compile(r"\d(?:\s*[-–])?\s*(?:页|pages?\b)", re.I),
    "比例": re.compile(r"\d\s*[%％]"),
}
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


def _lines(entry: ContentEntry, reference: date) -> list[str]:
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
            for part in _deadline_clauses(sentence, reference):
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


_COPY_SEPARATOR = re.compile(r"[，、]|,(?!\s*(?:\d{4}|at\b))|并且?|和|及|与|\s+and\s+", re.I)
_COPY_PAIR = re.compile(
    r"\s*(?:、|和|与|以及|及|并且?|&|,?\s*and)\s*"
    r"(?:(?:提交|上传|上交|submit|upload|hand in)\s*)?(?:(?:a|the|your)\s+)?",
    re.I,
)
_SHARED_COPY = re.compile(rf"(?:(?:a|the|your)\s+)?(?:{_DELIVERY.pattern})\s+(?:by|before)\b", re.I)


def _paired_dates(
    line: str, copies: list[re.Match[str]], reference: date
) -> tuple[str, str] | None:
    """「电子版和纸质版分别于 A 和 B 提交」的日期都在两种副本的同一侧。"""
    if not _COPY_PAIR.fullmatch(line[copies[0].end() : copies[1].start()]) or not _is_action(line):
        return None
    dates = _find_dated_parts(line, reference)
    if len(dates) != 2 or _OPENING_RE.search(line):
        return None
    first, second = dates[0][0], dates[1][0]
    if not (second < copies[0].start() or first >= copies[1].end()):
        return None
    # 只处理紧邻的两个并列日期。时间区间、改期与开放时间沿用普通规则。
    middle = line[first:second]
    split = re.search(r"(?:和|与|、|及|\band\b)\s*$", middle, re.I)
    if not split or ACTION.search(middle) or _DELIVERY.search(middle):
        return None
    end = copies[0].start() if second < copies[0].start() else len(line)
    left, right = middle[: split.start()], line[second:end]
    if re.search(r"分别|\brespectively\b", line, re.I):
        return f"Submit {copies[0][0]} by {left}", f"Submit {copies[1][0]} by {right}"
    # 没有明确指代时保留两份日期证据，不能推断哪一种副本采用哪一天。
    return f"Submit by {left}", f"Submit by {right}"


_BOTH_COPIES = re.compile(
    r"(?:两份(?:作业|副本)?|两者)?(?:提交)?(?:截止(?:日期|时间)?)?(?:现已|现|已|将)?(?:均|统一|都|一并)"
    r"|both (?:copies|deadlines)(?: are| were| have been| will be)?",
    re.I,
)


def _revised_pair(pair: tuple[str, ...], text: str, reference: date) -> tuple[str, ...] | None:
    """只替换明确指向的副本。未指明范围的改期单列为证据，由多日期冲突提示核对。"""
    for _, part in _deadline_fragments(text, reference):
        change = _DATE_CHANGE_RE.search(part)
        if not change or not _find_dated_parts(part[change.end() :], reference):
            return None
        subject = re.sub(r"^the ", "", part[: change.start()].strip(), flags=re.I)
        targets = ()
        if _DELIVERY.match(subject):
            copies = list(_DELIVERY.finditer(subject))
            targets = _channels(subject)
            if len(targets) != len(copies):
                return None
            subject = subject[copies[-1].end() :].strip()
        if _BOTH_COPIES.fullmatch(subject):
            targets = targets or ("纸质版", "电子版")
        elif not _CHANGE_PREFIX_RE.fullmatch(subject):
            return None
        if len(targets) == 2:
            pair = ()
        elif targets:
            pair = tuple(clause for clause in pair if targets[0] not in _channels(clause))
        pair += tuple(f"Submit {target} {part[change.start() :]}" for target in targets or ("",))
    return pair


def _copy_groups(parts: list[str], reference: date, course_title: str) -> Iterator[tuple[str, str]]:
    """先分开各自带日期的副本。区间中的简写月日未必能由普通单日分句器识别。"""

    def dated(text: str) -> bool:
        return bool(
            _find_dated_parts(text, reference) or _content_window(text, reference, course_title)
        )

    pending = []
    lines = enumerate(parts)
    for index, line in lines:
        # 同一句里的改期也可紧跟在成对日期后。只在确认前半句确有两份独立期限时拆开，
        # 保留原行作为证据，避免把英文日期的年份或共用一个期限的两份副本切开。
        head, revision = line, ""
        if change := _DATE_CHANGE_RE.search(line):
            comma = max(line.rfind(mark, 0, change.start()) for mark in "，,")
            if comma >= 0:
                head, revision = line[:comma].strip(), line[comma + 1 :].strip()
        copies = list(_DELIVERY.finditer(head))
        if len(copies) != 2 or _DATE_CHANGE_RE.search(head):
            pending.append(line)
            continue
        # 同一种副本重复出现时，不能凭“均”补出另一种交付要求。
        distinct = bool(copies[0]["printed"]) != bool(copies[1]["printed"])
        pair = _paired_dates(head, copies, reference)
        if not pair:
            for sep in _COPY_SEPARATOR.finditer(head, copies[0].end(), copies[1].start()):
                left, right = head[: sep.start()].strip(), head[sep.end() :].strip()
                if not (_is_action(left) and dated(left) and dated(right)):
                    continue
                if not revision and _is_action(right):
                    pending.append(left)
                    line = right
                elif _SHARED_COPY.match(right):
                    # “Submit a hard copy by … and a digital copy by …” 仅承接动作。
                    pair = left, "Submit " + right
                break
        if not pair or (revision and not distinct):
            pending.append(line)
            continue
        clauses: tuple[str, ...] = pair
        if revision:
            updated = _revised_pair(clauses, revision, reference)
            if not updated:
                pending.append(line)
                continue
            clauses = updated
        for group in _deadline_groups(pending, reference):
            yield group, ""
        pending.clear()
        while distinct and index + 1 < len(parts):
            updated = _revised_pair(clauses, parts[index + 1], reference)
            if not updated:
                break
            index, revision = next(lines)
            clauses = updated
            line += " / " + revision
        for clause in clauses:
            yield clause, line
    for group in _deadline_groups(pending, reference):
        yield group, ""


def _channels(text: str, clock: str = "") -> tuple[str, ...]:
    """并列交付共用期限。前置条件、评分依据等提到的另一种副本不绑定该期限。"""
    copies = list(_DELIVERY.finditer(text))
    if not copies:
        return ("",)
    first = "纸质版" if copies[0]["printed"] else "电子版"
    if len(copies) < 2 or bool(copies[0]["printed"]) == bool(copies[1]["printed"]):
        return (first,)
    second = "电子版" if first == "纸质版" else "纸质版"
    middle = text[copies[0].end() : copies[1].start()]
    if _COPY_PAIR.fullmatch(middle):
        return first, second
    if clock and (sep := _COPY_SEPARATOR.search(middle)):
        left = extract_times(text[: copies[0].end() + sep.start()])
        right = extract_times(text[copies[0].end() + sep.end() :])
        if left and right:
            return tuple(name for name, times in ((first, left), (second, right)) if clock in times)
    if ACTION.search(middle) and (
        re.match(r"\s*之?[前后]", middle)
        or re.search(r"\b(?:before|after)\s+\w+ing\b", text[: copies[0].start()], re.I)
    ):
        return (second,)
    return (first,)


def _timing(
    lines: list[str],
    reference: date,
    course_title: str,
    source_url: str,
    *,
    steps: list[ContentStep] | None = None,
    recorded_text: str = "",
) -> tuple[tuple[DeadlineEvidence, ...], _Window | None, str, str]:
    """只在提交语境里找时间。日期不确定时保留原句，交由用户核对。"""
    candidates: list[DeadlineEvidence] = []
    windows: dict[tuple[date, date], _Window] = {}
    fallback = ""
    # 免交和示例句不能参与改期推断，也不能让两边的句子相互承接。
    parts = ["。" if _excluded_notice(s) else s for s in lines]
    for line, original in _copy_groups(parts, reference, course_title):
        # 回读时子步骤可能被截短，时间原文也可能把同一句拆成两段。只补缺少的分句，
        # 避免把改期前的半句、尚未写出时刻的日期再算作独立交付。
        if recorded_text and (original or line) in recorded_text:
            continue
        if not _is_action(line):
            if not fallback and _RELATIVE.search(line) and len(line) <= 48:
                fallback = line
            continue
        if _RELATIVE.search(line):
            fallback = line[:160]
        if not _DATE_CHANGE_RE.search(line) and (
            span := _content_window(line, reference, course_title)
        ):
            if original:
                span = replace(span, text=original[:160])
            if steps is not None and span.days:
                for channel in _channels(line):
                    steps.append(ContentStep(channel, *span.days, "", span.year_inferred))
            if span.days and (span.days not in windows or not span.year_inferred):
                windows[span.days] = span
            fallback = span.text
            continue
        for stamp in _deadline_stamps(line, reference, source="content", source_url=source_url):
            if original:
                stamp = replace(stamp, text=original[:320])
            if stamp.year_inferred and stamp.day:
                stamp = replace(stamp, day=content_day(course_title, reference, stamp.day))
            if steps is not None and stamp.day:
                for channel in _channels(line, stamp.time):
                    steps.append(
                        ContentStep(
                            channel,
                            stamp.day,
                            None,
                            stamp.time,
                            stamp.year_inferred,
                            pending_revision=bool(
                                original and not channel and _DATE_CHANGE_RE.search(line)
                            ),
                        )
                    )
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
        # 日期相同时仍保留各自的交付原句，否则回读可能只剩另一份副本的旧日期。
        return records, None, " / ".join(dict.fromkeys(e.text for e in candidates))[:280], ""
    return (), None, fallback, MISSING_DATE


def content_step_loss(first: ContentSnapshot, revised: ContentSnapshot) -> str:
    """展示时合并同日同时刻，复查则按每种交付对象、日期类型分别核对。"""
    if first.has_body and not revised.has_body:
        return "正文"
    if lost := first.limits - revised.limits:
        return "、".join(sorted(lost)) + "限制"

    return delivery_time_loss(first.steps, revised.steps)


def has_pending_delivery(item: DueItem) -> bool:
    """已标明待定或相对时间的副本，不能借用另一种副本的过期日期。"""
    if not item.content_snapshot:
        return False
    dated = {step.channel for step in item.content_snapshot.steps}
    for line in item.deliverables:
        pending = _RELATIVE.search(line) or "下周" in line or "next week" in line.casefold()
        if pending and any(channel and channel not in dated for channel in _channels(line)):
            return True
    return False


def missing_delivery(previous: list[str] | tuple[str, ...], item: DueItem) -> bool:
    """日期另起一行或尚未公布时，同一句里仍可能要求交两种副本。"""
    if len(previous) > len(item.deliverables):
        return True
    required = {c for text in previous for c in _channels(text) if c}
    current = {c for text in item.deliverables for c in _channels(text)}
    if item.content_snapshot:
        current.update(step.channel for step in item.content_snapshot.steps)
    return bool(required - current)


def delivery_time_loss(first: tuple[ContentStep, ...], revised: tuple[ContentStep, ...]) -> str:
    """同一轮复查和跨轮清单核对使用相同的交付对象、日期类型与精度。"""

    def select(steps: tuple[ContentStep, ...], channel: str, window: bool) -> list[ContentStep]:
        # 未指定对象的期限可补上对象名称，已指定的纸质版却不能被电子版顶替。
        return [s for s in steps if (not channel or s.channel == channel) and bool(s.end) == window]

    # “现延期至”是一条尚未明确归属的证据。后续把同一日期落实到具体副本时，
    # 不再额外要求一个交付步骤。日期或时刻确实丢失时仍按原规则保护。
    def confirmed(step: ContentStep) -> bool:
        return step.pending_revision and any(
            s.channel
            and not s.end
            and s.day == step.day
            and len(s.time) >= len(step.time)
            and (step.year_inferred or not s.year_inferred)
            for s in revised
        )

    first = tuple(s for s in first if not confirmed(s))
    for channel, window in sorted({(s.channel, bool(s.end)) for s in first}):
        previous, current = select(first, channel, window), select(revised, channel, window)
        if len(current) < len(previous):
            return channel + ("交付区间" if window else "交付日期")
        if sum(not s.year_inferred for s in previous) > sum(not s.year_inferred for s in current):
            return channel + "交付年份"
        # 老师改期可以不再写时刻。同日变化则按秒、分、仅日期依次配对。
        for day in {s.day for s in current}:
            old = sorted((len(s.time) for s in previous if s.day == day), reverse=True)
            new = sorted((len(s.time) for s in current if s.day == day), reverse=True)
            if any(a > b for a, b in zip(old, new, strict=False)):
                return channel + "交付时刻"
    return ""


def saved_content_deadlines(
    text: str, reference: date, *, course_title: str = "", steps: list[ContentStep] | None = None
) -> tuple[DeadlineEvidence, ...]:
    """旧清单用斜线拼接原句，按与正文相同的规则区分提交日期和背景日期。"""
    records, _, _, _ = _timing(text.split(" / "), reference, course_title, "", steps=steps)
    return records


def saved_content_steps(
    delivery: list[str], excerpt: str, reference: date, course_title: str
) -> tuple[ContentStep, ...]:
    """兼容旧清单。时间摘录可能合并同日同刻，子步骤可能只包含改期前的半句。"""
    steps: list[ContentStep] = []
    if excerpt:
        saved_content_deadlines(excerpt, reference, course_title=course_title, steps=steps)
    for line in delivery:
        if line not in excerpt:
            _timing([line], reference, course_title, "", steps=steps, recorded_text=excerpt)
    return tuple(dict.fromkeys(steps))


def _details(lines: list[str]) -> tuple[tuple[str, ...], tuple[str, ...], frozenset[str]]:
    """保留原句中的交付顺序和限制，不从出现的文件格式推测提交渠道。"""
    delivery = []
    rules = []
    limits: set[str] = set()
    for line in lines:
        if _excluded_notice(line):
            continue
        if _is_action(line) and _DELIVERY.search(line):
            delivery.append(line[:160])
        # 格式要求常以逗号列举文件或补充条件，按完整句保留，避免产生片段。
        if _REQUIREMENT.search(line):
            if re.search(r"\bdownload\b|下载", line, re.I) and not _is_action(line):
                continue
            limits.update(name for name, pattern in _LIMITS.items() if pattern.search(line))
            rules.append(line if len(line) <= 280 else line[:279] + "…")
    # 在提交纸质版前上传电子版的原句放在纸质版提交时间前。
    delivery.sort(key=lambda t: not re.search(r"(?:纸质|纸本).{0,10}前.{0,22}电子版", t))
    return tuple(dict.fromkeys(delivery))[:4], tuple(dict.fromkeys(rules))[:7], frozenset(limits)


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
        headings = list(_deadline_clauses(entry.title, reference))
        candidates = _effective_clauses([*headings, *_lines(entry, reference)])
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

        steps: list[ContentStep] = []
        records, window, due_text, note = _timing(
            candidates, reference, course.title, entry.source_url, steps=steps
        )
        if note:
            reasons.append(note)
        delivery, rules, limits = _details(lines)
        evidence = [entry.title[:160], due_text, *(s[:160] for s in actions[:2])]
        task = DueItem(
            course_id=course.bb_id,
            course_code=course.code,
            course_title=course.title,
            title=content_task_title(course, entry.title),
            due_date=records[0].day if records else None,
            due_text=due_text,
            content_due_text=due_text,
            content_snapshot=ContentSnapshot(
                bool(lines), limits, tuple(dict.fromkeys(steps)), original_title=entry.title
            ),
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
