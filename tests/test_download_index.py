"""下载类型推断、作业归档与课程文件索引。"""

from __future__ import annotations

from pathlib import Path


def test_sniff_ext_pdf() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"%PDF-1.7 ...") == ".pdf"


def test_sniff_ext_zip_and_office() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"PK\x03\x04rest") == ".zip"
    assert sniff_ext(b"\xd0\xcf\x11\xe0\xa1\xb1") == ".doc"


def test_sniff_ext_notebook_vs_json() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b'{"cells": [], "nbformat": 4}') == ".ipynb"
    assert sniff_ext(b'{"key": "value"}') == ".json"


def test_sniff_ext_gzip_and_unknown() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"\x1f\x8b\x08") == ".gz"
    assert sniff_ext(b"\x00\x01\x02\x03") is None


def test_hw_num_extracts_number() -> None:
    from bb_sync.blackboard.downloader import HW_NUM

    m = HW_NUM.search("Homework 3.pdf")
    assert m is not None and m.group(1) == "3"
    m = HW_NUM.search("hw12 solution")
    assert m is not None and m.group(1) == "12"
    m = HW_NUM.search("DDA5002HW1_Fall26.pdf")
    assert m is not None and m.group(1) == "1"
    m = HW_NUM.search("ProblemSet3.pdf")
    assert m is not None and m.group(1) == "3"
    m = HW_NUM.search("作业2.pdf")
    assert m is not None and m.group(1) == "2"
    assert HW_NUM.search("lecture 1") is None
    # set 出现在单词内部（dataset / reset / subset）不是题号
    assert HW_NUM.search("dataset1.csv") is None
    assert HW_NUM.search("reset2.pdf") is None
    assert HW_NUM.search("subset3.zip") is None


def test_build_index_maps_names_and_sizes(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import SIZE_DEDUP_THRESHOLD, build_index

    (tmp_path / "a.pdf").write_bytes(b"x" * 10)
    big = tmp_path / "big.bin"
    big.write_bytes(b"y" * (SIZE_DEDUP_THRESHOLD + 1))

    index = build_index(tmp_path)
    assert "a.pdf" in index
    assert f"__size__{SIZE_DEDUP_THRESHOLD + 1}.bin" in index
    # 小文件不进体积索引
    assert "__size__10.pdf" not in index


def test_build_index_missing_dir_is_empty(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import build_index

    assert build_index(tmp_path / "nope") == {}


def test_build_index_preserves_rglob_order_for_duplicate_names(tmp_path: Path) -> None:
    """同名文件跨目录时仍按原先 rglob 顺序先到先得，避免索引指向悄然改变。"""
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "a" / "sub").mkdir(parents=True)
    (tmp_path / "b").mkdir()
    (tmp_path / "dup.txt").write_text("root")
    (tmp_path / "a" / "sub" / "dup.txt").write_text("deep")
    (tmp_path / "b" / "dup.txt").write_text("shallow")

    index = build_index(tmp_path)
    expected = next(
        path for path in tmp_path.rglob("*") if path.is_file() and path.name == "dup.txt"
    )
    assert index["dup.txt"] == expected


def test_build_index_prunes_git_and_venv_dirs(tmp_path: Path) -> None:
    """遍历层剪枝 .git/.venv，但保留其他目录（如 .claude）的原有索引语义。"""
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "lectures").mkdir()
    (tmp_path / "lectures" / "ok.pdf").write_bytes(b"x")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "keep.pdf").write_bytes(b"k")
    for dirname in (".git", ".venv"):
        ignored = tmp_path / dirname
        ignored.mkdir()
        (ignored / "ignored.pdf").write_bytes(b"y")
    nested = tmp_path / "lectures" / ".venv"
    nested.mkdir()
    (nested / "nested.pdf").write_bytes(b"z")

    index = build_index(tmp_path)

    assert index["ok.pdf"] == tmp_path / "lectures" / "ok.pdf"
    assert index["keep.pdf"] == tmp_path / ".claude" / "keep.pdf"
    assert "ignored.pdf" not in index
    assert "nested.pdf" not in index


def test_build_index_ignores_part_files(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "done.pdf").write_bytes(b"x")
    (tmp_path / "half.pdf.part").write_bytes(b"y" * 60_000)

    index = build_index(tmp_path)

    assert "done.pdf" in index
    assert not any(path.name.endswith(".part") for path in index.values())
