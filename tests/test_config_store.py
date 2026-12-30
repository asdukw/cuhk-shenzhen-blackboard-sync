"""配置文件的逐行编辑、键值解析和注释保留。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bb_sync.core import config_store
from bb_sync.core.errors import (
    ConfigError,
    NotFoundError,
)

BASE_YAML = """\
# 顶层注释
root: ~/courses        # 行尾注释
include: all

# 课程映射
course_dirs:
  CSC5010: CSC5010_AI
  DDA5002: DDA5002_DS

max_depth: 3
"""


def _lines(text: str) -> list[str]:
    return text.splitlines()


def test_set_top_level_replaces_value_keeps_comments() -> None:
    lines = _lines(BASE_YAML)
    config_store.set_top_level(lines, "root", "D:/courses")
    out = "\n".join(lines)
    assert "root: D:/courses" in out
    assert "# 顶层注释" in out  # 独立注释行保留


def test_set_top_level_appends_when_missing() -> None:
    lines = _lines("include: all\n")
    config_store.set_top_level(lines, "max_depth", "5")
    assert "max_depth: 5" in "\n".join(lines)


def test_set_nested_updates_existing_child() -> None:
    lines = _lines(BASE_YAML)
    config_store.set_nested(lines, "course_dirs", "CSC5010", "Renamed")
    out = "\n".join(lines)
    assert "  CSC5010: Renamed" in out
    assert "DDA5002: DDA5002_DS" in out  # 兄弟键不受影响


def test_set_nested_adds_new_child_under_existing_block() -> None:
    lines = _lines(BASE_YAML)
    config_store.set_nested(lines, "course_dirs", "NEW1000", "NEW_1000")
    out = "\n".join(lines)
    assert "NEW1000: NEW_1000" in out
    # 新子键必须落在 course_dirs 块内，而不是 max_depth 之后
    block = out.split("course_dirs:")[1].split("max_depth:")[0]
    assert "NEW1000" in block


def test_set_nested_expands_flow_mapping() -> None:
    """``course_dirs: {}`` 应被展开为块式并插入子键。"""
    lines = _lines("course_dirs: {}\nroot: ~/courses\n")
    config_store.set_nested(lines, "course_dirs", "CSC5010", "X")
    out = "\n".join(lines)
    assert "course_dirs:" in out
    assert "CSC5010: X" in out


def test_set_nested_creates_block_when_parent_missing() -> None:
    lines = _lines("root: ~/courses\n")
    config_store.set_nested(lines, "course_dirs", "CSC5010", "X")
    out = "\n".join(lines)
    assert "course_dirs:" in out
    assert "  CSC5010: X" in out


def test_set_nested_rejects_scalar_parent() -> None:
    lines = _lines("root: ~/courses\n")
    with pytest.raises(ConfigError, match="不是映射"):
        config_store.set_nested(lines, "root", "child", "v")


def test_unset_top_level_scalar_removes_line() -> None:
    lines = _lines(BASE_YAML)
    config_store.unset_top_level(lines, "max_depth")
    assert "max_depth" not in "\n".join(lines)


def test_unset_top_level_mapping_resets_to_flow_empty() -> None:
    lines = _lines(BASE_YAML)
    config_store.unset_top_level(lines, "course_dirs")
    out = "\n".join(lines)
    assert "course_dirs: {}" in out
    assert "CSC5010" not in out


def test_unset_top_level_missing_raises_not_found() -> None:
    with pytest.raises(NotFoundError):
        config_store.unset_top_level(_lines("root: x\n"), "nope")


def test_unset_nested_removes_child() -> None:
    lines = _lines(BASE_YAML)
    config_store.unset_nested(lines, "course_dirs", "CSC5010")
    out = "\n".join(lines)
    assert "CSC5010" not in out
    assert "DDA5002" in out


def test_unset_nested_missing_raises_not_found() -> None:
    with pytest.raises(NotFoundError):
        config_store.unset_nested(_lines(BASE_YAML), "course_dirs", "NOPE")


def test_parse_value_yaml_scalars() -> None:
    assert config_store.parse_value("3") == 3
    assert config_store.parse_value("true") is True
    assert config_store.parse_value("all") == "all"
    assert config_store.parse_value("[a, b]") == ["a", "b"]


def test_parse_value_rejects_mapping() -> None:
    with pytest.raises(ConfigError, match="点号"):
        config_store.parse_value("{a: b}")


def test_apply_to_file_roundtrip(tmp_path: Path) -> None:
    target = tmp_path / "config.yaml"
    target.write_text(BASE_YAML, encoding="utf-8")
    config_store.apply_to_file(target, "root", "D:/x")
    assert "root: D:/x" in target.read_text(encoding="utf-8")
    config_store.apply_to_file(target, "course_dirs.CSC5010", None)
    assert "CSC5010" not in target.read_text(encoding="utf-8")


def test_apply_to_file_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="不存在"):
        config_store.apply_to_file(tmp_path / "nope.yaml", "root", "x")
