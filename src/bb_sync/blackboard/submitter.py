"""作业代提交：把本地文件上传到 Blackboard 作业提交页。

与同步流程复用同一套浏览器 profile（登录态）和 ADFS 登录逻辑，区别只在方向：
同步是「下载」到本地，这里是「上传」到站点。

提交是不可逆动作，所以真正的提交动作由命令层的 ``--yes`` 控制；本模块只负责
「打开页面 → 挂文件 → 点提交 → 确认回执」。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync import ISSUES_URL
from bb_sync.blackboard.models import BASE
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import BbSyncError, NotFoundError, UsageError
from bb_sync.core.output import Console
from bb_sync.core.timeouts import NAVIGATION_MS, NAVIGATION_SLOW_MS

_UPLOAD_PAGE_SETTLE_MS = 1_500
_TERMS_SETTLE_MS = 300
_NEW_ATTEMPT_SETTLE_MS = 800
_FILE_CONTROL_TIMEOUT_MS = 15_000
_ATTACHMENT_SETTLE_MS = 500

# 创建新提交或提交作业后的导航时限与回执轮询独立于只读页面的重试策略。
_SUBMIT_NAVIGATION_MS = 60_000
_RECEIPT_POLL_MS = 1_000
_RECEIPT_ATTEMPTS = 12

#: 作业提交页路径
UPLOAD_PATH = "/webapps/assignment/uploadAssignment"

#: Blackboard 内部 ID 形如 ``_18482_1``
_ID_RE = re.compile(r"^_[0-9A-Za-z]+_1$")

#: 文件选择框
_FILE_INPUT = "input[type='file']"

#: 「浏览我的电脑」按钮的候选选择器（中英文界面都覆盖）
_BROWSE_SELECTORS = (
    "text=Browse My Computer",
    "text=Browse",
    "text=浏览我的电脑",
    "text=浏览",
)

#: 提交按钮的候选选择器
_SUBMIT_SELECTORS = (
    "#bottom_Submit",
    "input[name='bottom_Submit']",
    "input[type='submit'][value*='Submit' i]",
    "button:has-text('Submit')",
    "button:has-text('提交')",
)

#: 已有提交页上的「Start New」按钮
_START_NEW_SELECTORS = (
    "input[name='bottom_Start New']",
    "input[value='Start New']",
    "button:has-text('Start New')",
)

#: 首次访问站点时可能出现的隐私 / 条款遮罩确认按钮
_TERMS_OK_SELECTOR = "#agree_button"

#: 备注输入框
_COMMENT_SELECTORS = (
    "#commentsText",
    "textarea[name='student_comment']",
    "textarea#student_comment",
)

#: 提交成功后页面会出现的字样（全部按小写比较）
_SUCCESS_MARKERS = (
    "submission receipt",
    "review submission history",
    "has been submitted",
    "was submitted",
    "已提交",
    "提交成功",
    "已收到",
)

#: 命中这些字样说明提交被站点拒绝，需要原样报给用户
_FAILURE_MARKERS = (
    "file is too large",
    "exceeded the maximum",
    "file type is not allowed",
    "not permitted",
    "access denied",
    "文件过大",
    "不允许的文件类型",
    "无权限",
)


@dataclass(frozen=True)
class AssignmentTarget:
    """一次提交的定位信息：课程 + 作业内容 ID。"""

    course_id: str
    content_id: str

    @property
    def upload_url(self) -> str:
        """作业提交页地址（mode=view 打开可编辑的提交表单）。"""
        return (
            f"{BASE}{UPLOAD_PATH}?content_id={self.content_id}"
            f"&course_id={self.course_id}&group_id=&mode=view"
        )

    def as_dict(self) -> dict[str, str]:
        return {
            "course_id": self.course_id,
            "content_id": self.content_id,
            "url": self.upload_url,
        }


@dataclass(frozen=True)
class SubmitResult:
    """一次提交的结果。"""

    target: AssignmentTarget
    files: list[Path]
    page_url: str
    message: str = ""
    resubmit: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            **self.target.as_dict(),
            "files": [str(p) for p in self.files],
            "resubmit": self.resubmit,
            "submitted": True,
            "page_url": self.page_url,
            "message": self.message,
        }


def build_target(course_id: str, content_id: str) -> AssignmentTarget:
    """校验并组装 :class:`AssignmentTarget`。"""
    for name, value in (("course_id", course_id), ("content_id", content_id)):
        if not _ID_RE.match((value or "").strip()):
            raise UsageError(
                f"{name} 格式不对：{value or '(空)'}",
                "Blackboard 的内部 ID 形如 _18482_1；也可以整条粘贴作业页 URL 用 --url",
            )
    return AssignmentTarget(course_id.strip(), content_id.strip())


def parse_assignment_url(url: str) -> AssignmentTarget:
    """从作业页 URL 里解析出课程 / 作业 ID。"""
    parsed = urlparse(url.strip())
    if "bb.cuhk.edu.cn" not in parsed.netloc.lower():
        raise UsageError(
            f"不是 Blackboard 链接：{url}",
            "请粘贴 bb.cuhk.edu.cn 的作业提交页地址（浏览器地址栏整条复制）",
        )
    query = parse_qs(parsed.query)
    course_id = (query.get("course_id") or [""])[0]
    content_id = (query.get("content_id") or [""])[0]
    if not course_id or not content_id:
        raise UsageError(
            "链接里缺少 course_id / content_id",
            "打开的是作业列表页？请在具体作业的提交页复制地址，或改用 --course / --content",
        )
    return build_target(course_id, content_id)


def resolve_files(raw: list[str]) -> list[Path]:
    """把命令行传入的路径展开成绝对路径，并校验可读。"""
    files: list[Path] = []
    for item in raw:
        path = Path(item).expanduser()
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
        if not path.exists():
            raise NotFoundError(
                f"文件不存在：{path}",
                "检查路径拼写；路径含空格时用引号包起来",
            )
        if not path.is_file():
            raise UsageError(f"不是普通文件：{path}", "作业提交只接受单个文件，不支持目录")
        files.append(path)
    if not files:
        raise UsageError("至少要给一个 --file", "例如 --file submission.zip")
    return files


def _first_present(page: Page, selectors: tuple[str, ...]) -> str | None:
    """返回第一个存在且可见的选择器。"""
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if locator.count() and locator.is_visible():
                return selector
        except Exception as exc:
            if is_target_closed(exc):
                raise
            continue
    return None


def _body_text(page: Page) -> str:
    """取页面正文；页面正在跳转等情况下返回空串。"""
    try:
        return page.inner_text("body")
    except Exception as exc:
        if is_target_closed(exc):
            raise
        return ""


def existing_submission(page: Page) -> str | None:
    """页面是「提交历史」时，返回已有提交的时间（解析不到就给占位文本）。

    Blackboard 在作业已提交后会直接打开 ``Review Submission History``，页面里
    没有文件输入框。此时**不能**继续找上传控件、更不能重试提交，否则要么报一个
    看不懂的错，要么把「已经有提交」误当成失败。
    """
    url = page.url.lower()
    text = _body_text(page)
    if "reviewsubmission" not in url and "review submission history" not in text.lower():
        return None

    match = re.search(r"\d{1,2}/\d{1,2}/\d{2,4}\s+\d{1,2}:\d{2}\s*(?:AM|PM)?", text, re.I)
    return match.group(0) if match else "（页面未显示时间）"


def _accept_terms_if_needed(page: Page) -> bool:
    """关闭首次访问时可能挡住表单的隐私 / 条款遮罩。"""
    try:
        button = page.locator(_TERMS_OK_SELECTOR).first
        if button.count() and button.is_visible():
            button.click()
            page.wait_for_timeout(_TERMS_SETTLE_MS)
            return True
    except Exception as exc:
        if is_target_closed(exc):
            raise
    return False


def _start_new_attempt(page: Page, console: Console) -> None:
    """在已有提交的回执页点击 Start New，并确认已进入新的上传表单。"""
    selector = _first_present(page, _START_NEW_SELECTORS)
    if selector is None:
        raise BbSyncError(
            "已有提交，但页面上找不到 Start New 按钮",
            "可能该作业不允许追加提交，或站点布局已改版；可加 --headed 打开页面确认",
        )

    console.step("[submit] 已有提交，点击 Start New 创建追加提交")
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=_SUBMIT_NAVIGATION_MS):
            page.click(selector)
    except PWTimeout:
        page.wait_for_load_state("domcontentloaded", timeout=NAVIGATION_MS)

    page.wait_for_timeout(_NEW_ATTEMPT_SETTLE_MS)
    _accept_terms_if_needed(page)
    try:
        page.wait_for_selector(_FILE_INPUT, state="attached", timeout=_FILE_CONTROL_TIMEOUT_MS)
    except PWTimeout as exc:
        raise BbSyncError(
            "点击 Start New 后没有进入新的上传表单",
            "可能该作业不允许追加提交；可加 --headed 打开页面确认",
        ) from exc
    if existing_submission(page) is not None:
        raise BbSyncError(
            "点击 Start New 后仍停留在提交历史页，本次没有上传",
            "可能该作业不允许追加提交；可加 --headed 打开页面确认",
        )


def _attach_files(page: Page, files: list[Path]) -> None:
    """把文件挂到页面的文件输入框上。"""
    inputs = page.locator(_FILE_INPUT)
    if inputs.count():
        inputs.first.set_input_files([str(p) for p in files])
        return

    selector = _first_present(page, _BROWSE_SELECTORS)
    if selector is None:
        raise BbSyncError(
            "页面上找不到文件上传控件",
            "可能打开的不是提交页，或站点结构已改版；用 --headed 打开页面确认，"
            f"也可以到 {ISSUES_URL} 反馈",
        )

    with page.expect_file_chooser(timeout=_FILE_CONTROL_TIMEOUT_MS) as chooser_info:
        page.click(selector)
    chooser_info.value.set_files([str(p) for p in files])


def _fill_comment(page: Page, comment: str) -> None:
    """填写提交备注（页面没有备注框时忽略）。"""
    if not comment:
        return
    selector = _first_present(page, _COMMENT_SELECTORS)
    if selector is None:
        return
    page.fill(selector, comment)


def _click_submit(page: Page) -> None:
    """点提交；站点弹确认框时直接确认。"""
    selector = _first_present(page, _SUBMIT_SELECTORS)
    if selector is None:
        raise BbSyncError(
            "找不到提交按钮",
            "页面可能已提交过（只显示回执），或布局改版；用 --headed 打开页面确认",
        )

    page.on("dialog", lambda dialog: dialog.accept())
    click_attempted = False
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=_SUBMIT_NAVIGATION_MS):
            # 点击本身也可能在请求发出后才超时。之后只能核对回执，不能再点。
            click_attempted = True
            page.click(selector)
    except PWTimeout as exc:
        if not click_attempted:
            raise BbSyncError(
                "准备监听页面跳转时超时，本次未点击提交",
                "请检查浏览器和网络状态",
            ) from exc


def _wait_confirmation(page: Page, console: Console, before: str) -> str:
    """只认点击后新增的回执，不能把原表单里的说明当作提交成功。"""
    previous = before.lower()
    # 当前页可能由表单 POST 返回，刷新可能再次提交。只读取当前页面的回执。
    for _ in range(_RECEIPT_ATTEMPTS):
        text = _body_text(page)
        lowered = text.lower()
        for marker in _FAILURE_MARKERS:
            if marker in lowered:
                detail = " ".join(text.split())[:300]
                raise BbSyncError(
                    f"站点拒绝了这次提交（命中「{marker}」）：{detail}",
                    "用 --headed 重新运行，在浏览器里看清具体提示（文件大小 / 类型 / 权限）",
                )
        for marker in _SUCCESS_MARKERS:
            if lowered.count(marker) > previous.count(marker):
                console.success("站点已返回提交回执")
                return " ".join(text.split())[:400]

        page.wait_for_timeout(_RECEIPT_POLL_MS)

    raise BbSyncError(
        "点击提交后没有等到回执页",
        "提交结果未知，请到 Blackboard 作业页核对提交历史和附件，避免重复提交",
    )


def submit_assignment(
    page: Page,
    target: AssignmentTarget,
    files: list[Path],
    console: Console,
    *,
    comment: str = "",
    resubmit: bool = False,
) -> SubmitResult:
    """在已登录的页面上完成一次作业提交。"""
    console.step(f"[submit] 打开作业页 {target.upload_url}")
    page.goto(target.upload_url, wait_until="domcontentloaded", timeout=NAVIGATION_SLOW_MS)
    page.wait_for_timeout(_UPLOAD_PAGE_SETTLE_MS)
    _accept_terms_if_needed(page)

    if "adfs" in page.url.lower() or "/webapps/login" in page.url.lower():
        raise BbSyncError(
            "打开作业页时被退回登录页",
            "登录态已失效；重跑一次让 bb-sync 重新登录（必要时加 --headed）",
        )

    if (when := existing_submission(page)) is not None:
        if not resubmit:
            raise BbSyncError(
                f"该作业已有提交记录（{when}），本次没有追加提交",
                "确认该作业允许追加提交后，重新运行并加 --resubmit；真正追加时仍需同时加 --yes",
            )
        console.log(f"[submit] 检测到已有提交（{when}），将保留旧记录并创建新 attempt")
        _start_new_attempt(page, console)

    console.step(f"[submit] 挂载 {len(files)} 个文件")
    _attach_files(page, files)
    _fill_comment(page, comment)
    page.wait_for_timeout(_ATTACHMENT_SETTLE_MS)

    console.step("[submit] 点击提交")
    before = _body_text(page)
    if not before.strip():
        raise BbSyncError(
            "无法读取提交前的页面，本次未点击提交",
            "请检查页面是否加载完整",
        )
    _click_submit(page)
    message = _wait_confirmation(page, console, before)

    return SubmitResult(
        target=target,
        files=files,
        page_url=page.url,
        message=message,
        resubmit=resubmit,
    )


__all__ = [
    "AssignmentTarget",
    "SubmitResult",
    "build_target",
    "parse_assignment_url",
    "resolve_files",
    "submit_assignment",
]
