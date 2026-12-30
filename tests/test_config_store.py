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


@pytest.mark.parametrize(
    "value",
    [
        "CSC5010",
        "[CSC5010, DDA5002]",
        "[CSC5010,\n DDA5002\n]",
        "\n  - CSC5010\n  # 另一门课程\n  - DDA5002",
        "\n- CSC5010\n- DDA5002",
    ],
)
@pytest.mark.parametrize("new", [None, "all"])
def test_edit_whole_include_keeps_neighbours(tmp_path: Path, value: str, new: str | None) -> None:
    from bb_sync.core.config import load_settings, read_raw

    target = tmp_path / "config.yaml"
    before = "extra:\n  include: [keep]  # 同名子键\n"
    after = '# 下一项\nroot: "D:/my # courses"\n'
    target.write_text(f"{before}include: {value}\n{after}", encoding="utf-8")

    config_store.apply_to_file(target, "include", new)

    text = target.read_text(encoding="utf-8")
    assert text.startswith(before) and text.endswith(after)
    assert ("# 另一门课程" in text) == ("# 另一门课程" in value)
    assert load_settings(target)[0].include == "all"
    assert ("include" in read_raw(target)) == (new is not None)


def test_unset_keywords_restores_defaults_not_empty_mapping(tmp_path: Path) -> None:
    from bb_sync.core.config import DEFAULT_KEYWORDS, load_settings

    target = tmp_path / "config.yaml"
    target.write_text("keywords:\n  lectures: [custom]\n  tutorials: [lab]\n", encoding="utf-8")
    config_store.apply_to_file(target, "keywords", None)
    assert load_settings(target)[0].keywords == DEFAULT_KEYWORDS


@pytest.mark.parametrize("style", ["block", "flow"])
def test_edit_keyword_list_then_remove_last_child(tmp_path: Path, style: str) -> None:
    from bb_sync.core.config import DEFAULT_KEYWORDS, load_settings

    target = tmp_path / "config.yaml"
    mapping = (
        "\n  lectures:\n    - slides\n    - notes\n  tutorials:\n    - lab"
        if style == "block"
        else "{lectures: [slides, notes], tutorials: [lab]}"
    )
    target.write_text(f"keywords: {mapping}\n# 下一个键\nmax_depth: 5\n", encoding="utf-8")
    config_store.apply_to_file(target, "keywords.lectures", "[new]")
    assert load_settings(target)[0].keywords == {"lectures": ["new"], "tutorials": ["lab"]}
    config_store.apply_to_file(target, "keywords.tutorials", None)
    assert load_settings(target)[0].keywords == {"lectures": ["new"]}
    config_store.apply_to_file(target, "keywords.lectures", None)
    settings, _ = load_settings(target)
    assert settings.keywords == DEFAULT_KEYWORDS and settings.max_depth == 5
    assert "# 下一个键" in target.read_text(encoding="utf-8")


def test_course_directory_flow_updates_preserve_siblings_and_comments(tmp_path: Path) -> None:
    from bb_sync.core.config import load_settings

    target = tmp_path / "config.yaml"
    target.write_text('course_dirs: {CSC5010: "AI #1", DDA5002: DS}  # 命名\n', encoding="utf-8")
    config_store.apply_to_file(target, "course_dirs.MDS5122", "DL")
    config_store.apply_to_file(target, "course_dirs.DDA5002", None)
    assert load_settings(target)[0].course_dirs == {"CSC5010": "AI #1", "MDS5122": "DL"}
    assert "# 命名" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("include", "[false]"),
        ("root", "[path]"),
        ("max_depth", "11"),
        ("announcements", "maybe"),
        ("keywords.lectures", "string"),
        ("course_dirs.CSC5010", "[AI]"),
    ],
)
def test_invalid_edit_keeps_file_even_with_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    target = tmp_path / "config.yaml"
    target.write_text(BASE_YAML, encoding="utf-8")
    monkeypatch.setenv("BB_SYNC_MAX_DEPTH", "2")
    before = target.read_bytes()
    with pytest.raises(ConfigError):
        config_store.apply_to_file(target, key, value)
    assert target.read_bytes() == before


@pytest.mark.parametrize("value", ["false", "0", "[]", "''"])
def test_set_wrong_mapping_type_does_not_clear_directories(tmp_path: Path, value: str) -> None:
    target = tmp_path / "config.yaml"
    target.write_text(BASE_YAML, encoding="utf-8")
    with pytest.raises(ConfigError):
        config_store.apply_to_file(target, "course_dirs", value)
    assert target.read_text(encoding="utf-8") == BASE_YAML


def test_unset_multiline_include_keeps_trailing_comment() -> None:
    lines = ["include: [CSC5010,", "          DDA5002]  # 选课范围", "max_depth: 2"]
    config_store.unset_top_level(lines, "include")
    assert lines == ["# 选课范围", "max_depth: 2"]


def test_unset_last_course_directory_keeps_empty_mapping() -> None:
    lines = ["course_dirs: # 课程目录", "  CSC5010: AI", "include: all"]
    config_store.unset_nested(lines, "course_dirs", "CSC5010")
    assert lines == ["course_dirs: {} # 课程目录", "include: all"]


def test_removing_block_list_preserves_only_real_comments() -> None:
    lines = [
        "include: # 范围",
        '  - "CSC#1"  # 第一门',
        "  - DDA5002  # 第二门",
        "# 后续配置",
        "root: ~/courses",
    ]
    config_store.unset_top_level(lines, "include")
    assert [line.strip() for line in lines] == [
        "# 范围",
        "# 第一门",
        "# 第二门",
        "# 后续配置",
        "root: ~/courses",
    ]


def test_bad_yaml_or_duplicate_target_not_overwritten(tmp_path: Path) -> None:
    target = tmp_path / "config.yaml"
    for original in ("include: [a\n", "include: all\ninclude: [a]\n"):
        target.write_text(original, encoding="utf-8")
        with pytest.raises(ConfigError):
            config_store.apply_to_file(target, "include", None)
        assert target.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("suffix", [",", " ,  ", " # 保留, 注释\n,"])
def test_unset_only_key_with_trailing_comma(tmp_path: Path, suffix: str) -> None:
    from bb_sync.core.config import load_settings, read_raw

    target = tmp_path / "config.yaml"
    target.write_text(f"{{include: [CSC5010]{suffix}}} # 范围\n", encoding="utf-8")
    config_store.apply_to_file(target, "include", None)
    assert read_raw(target) == {}
    assert load_settings(target)[0].include == "all"
    text = target.read_text(encoding="utf-8")
    assert "# 范围" in text
    if "#" in suffix:
        assert "# 保留, 注释" in text
