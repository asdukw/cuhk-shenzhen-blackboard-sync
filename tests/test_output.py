"""终端输出中的待办明细、文件清单和诊断通道。"""

from __future__ import annotations


class _RecordingConsole:
    """记录诊断输出的假 Console：``line`` 的片段按文本拼回整行。"""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.rules: list[str] = []

    def log(self, message: str = "", **kwargs: object) -> None:
        self.messages.append(message)

    def line(self, *segments: tuple[str, str]) -> None:
        self.messages.append("".join(chunk for chunk, _style in segments))

    def rule(self, title: str = "") -> None:
        self.rules.append(title)


def test_print_due_details_one_item_per_line() -> None:
    from datetime import date
    from typing import cast

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core import sync_output
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    sync_output.print_due_details(
        console,
        [
            DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 10)),
            DueItem("_2_1", "MDS5122", "DL", "Reading", None),
            DueItem("_3_1", "MDS5020", "DM", "Quiz 1", date(2026, 10, 13), kind="quiz"),
            DueItem("_4_1", "CSC5010", "AI", "Final Exam", date(2026, 12, 15), kind="exam"),
            DueItem(
                "_5_1",
                "DDA5002",
                "DDA",
                "Assignment 5",
                date(2026, 11, 13),
                aliases=("Homework assignment 4",),
            ),
        ],
        today=date(2026, 10, 14),
    )

    # 只有已经过去的条目带状态：逾期的是「还没交」，考完的是「已经考过」。
    # 明细行也要带上来源分歧，终端里就能看出教务的编号与公告对不上。
    assert fake.rules == ["待办明细"]
    assert fake.messages == [
        "[due] 2026-10-10（逾期 4 天） | CSC5010 | Homework 1",
        "[due] 日期未知 | MDS5122 | Reading",
        "[due] 2026-10-13（已过 1 天） | MDS5020 | 【测验】Quiz 1",
        "[due] 2026-12-15 | CSC5010 | 【考试】Final Exam",
        "[due] 2026-11-13 | DDA5002 | Assignment 5（公告称 Homework assignment 4）",
    ]


def test_print_saved_files_one_item_per_line() -> None:
    from typing import cast

    from bb_sync.blackboard.models import SavedFile
    from bb_sync.core import sync_output
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    sync_output.print_saved_files(
        console,
        [
            SavedFile(
                "CSC5010", "lectures", "lectures/Lec 5.pdf", "C:/courses/CSC5010/lectures/Lec 5.pdf"
            ),
            SavedFile(
                "MDS5020",
                "assignments",
                "assignments/hw2/report.pdf",
                "C:/courses/MDS5020/assignments/hw2/report.pdf",
            ),
        ],
    )

    assert fake.rules == ["新下载明细"]
    assert fake.messages == [
        "[new] CSC5010 | lectures/Lec 5.pdf",
        "[new] MDS5020 | assignments/hw2/report.pdf",
    ]


def test_print_saved_files_skips_empty_section() -> None:
    from typing import cast

    from bb_sync.core import sync_output
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    sync_output.print_saved_files(console, [])

    # 没有新文件时不打标题，避免空区块
    assert fake.rules == []
    assert fake.messages == []


def test_console_line_writes_to_stderr_without_ansi_when_not_tty(capsys) -> None:
    """带样式的诊断行只走 stderr；非 TTY（测试 / 管道）下不发转义序列。"""
    from bb_sync.core.output import Console

    Console().line(("课程 ", ""), ("CSC5010", "cyan"))
    out, err = capsys.readouterr()
    assert out == ""
    assert "课程 CSC5010" in err
    assert "" not in err

    Console(quiet=True).line(("课程 ", ""), ("CSC5010", "cyan"))
    out, err = capsys.readouterr()
    assert (out, err) == ("", "")


def test_print_due_details_empty_writes_congratulations() -> None:
    from typing import cast

    from bb_sync.core import sync_output
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    sync_output.print_due_details(console, [])

    # 没有待办时不打印空的明细标题
    assert fake.rules == []
    assert fake.messages == ["[due] Congratulations! 没有待办。"]
