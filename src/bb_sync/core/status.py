"""作业提交状态解析的兼容重导出层。

纯解析逻辑已归位至 :mod:`bb_sync.blackboard.status_parsing`，本模块保留全部公开符号的
向后兼容导入路径，并切断 ``bb_sync.blackboard.status`` 到 ``bb_sync.core.status`` 的反向依赖。
"""

from __future__ import annotations

from bb_sync.blackboard.status_parsing import (
    STATUS_LABELS,
    match_assignment_link,
    needs_receipt,
    normalize_status,
    parse_grade_rows,
    parse_submission_files,
    status_label,
)

__all__ = [
    "STATUS_LABELS",
    "match_assignment_link",
    "needs_receipt",
    "normalize_status",
    "parse_grade_rows",
    "parse_submission_files",
    "status_label",
]
