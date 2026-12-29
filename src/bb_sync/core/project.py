"""公告、课程入口与旧清单共用的项目阶段标识。"""

import re

_ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
PROJECT_STAGE = re.compile(
    r"\b(?P<name>(?:(?:final|course|group|capstone|term|midterm)\s+)?project"
    r"(?:\s*#?\s*\d{1,2})?)[\s:–—-]+part\s*#?\s*(?P<part>[1-9]\d?|[IVX]+|[A-Z])\b",
    re.I,
)


def project_stage(text: str, *, full: bool = False) -> str | None:
    """保留项目名称和编号，仅将明确的罗马阶段号转换成目录常用的阿拉伯数字。"""
    match = PROJECT_STAGE.fullmatch(text.strip()) if full else PROJECT_STAGE.search(text)
    if not match:
        return None
    part = match["part"].upper()
    if part in _ROMAN:
        part = str(_ROMAN.index(part) + 1)
    name = " ".join(match["name"].split()).title()
    return f"{name} - Part {part}"
