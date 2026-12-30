"""配置分层、行级 YAML 编辑与下载根目录校验的纯逻辑单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bb_sync.core import config_store
from bb_sync.core.config import (
    DEFAULT_CONFIG_TEXT,
    Settings,
    config_target,
    ensure_config_file,
    load_settings,
    read_raw,
)
from bb_sync.core.errors import ConfigError, NotFoundError

# ---------------------------------------------------------------- config_store：行级编辑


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
    "raw_root",
    [
        r"C:\Temp\my courses #1",
        r"C:\Temp\a: b",
        "  leading and trailing  ",
        "#hash-start",
        "dir, with, comma",
        "true",
        "12345",
        "",
    ],
)
def test_apply_to_file_quotes_hazardous_root_scalars_and_roundtrips(
    tmp_path: Path, raw_root: str
) -> None:
    """含 `` #``、``: ``、首尾空白、逗号或 YAML 关键字的标量必须自动引号转义且无损回读。"""
    target = tmp_path / "config.yaml"
    target.write_text("# 头部注释\nroot: ~/courses  # 行内注释\nmax_depth: 3\n", encoding="utf-8")

    config_store.apply_to_file(target, "root", raw_root)

    text = target.read_text(encoding="utf-8")
    assert "# 头部注释" in text
    assert "# 行内注释" in text
    settings, _ = load_settings(target)
    assert settings.root == raw_root
    assert settings.max_depth == 3


def test_apply_to_file_consecutive_edits_with_hash_in_quotes_preserve_inline_comment(
    tmp_path: Path,
) -> None:
    """原值已带引号内 ``#`` 时再次编辑，仍只保留真正的行尾注释。"""
    target = tmp_path / "config.yaml"
    target.write_text("root: ~/courses  # 下载目录\n", encoding="utf-8")

    config_store.apply_to_file(target, "root", r"C:\Temp\my courses #1")
    config_store.apply_to_file(target, "root", r"C:\Temp\other: dir #2")

    text = target.read_text(encoding="utf-8")
    assert "# 下载目录" in text
    assert text.count("# 下载目录") == 1
    assert load_settings(target)[0].root == r"C:\Temp\other: dir #2"


def test_apply_to_file_roundtrip_guard_catches_silent_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """即使编码器退化返回未转义的 `` #``，写后回读一致性校验也必须拦截并不脏写原文件。"""
    target = tmp_path / "config.yaml"
    target.write_text("root: ~/courses\n", encoding="utf-8")
    before = target.read_bytes()

    monkeypatch.setattr(
        config_store,
        "_encode_value",
        lambda key, raw: (raw, raw),
    )

    with pytest.raises(ConfigError, match="回读值与输入不一致"):
        config_store.apply_to_file(target, "root", r"C:\Temp\my courses #1")
    assert target.read_bytes() == before


@pytest.mark.parametrize("style", ["block", "flow"])
def test_edit_keyword_list_and_remove_last_child_restores_default(
    tmp_path: Path, style: str
) -> None:
    from bb_sync.core.config import DEFAULT_KEYWORDS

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
    assert settings.keywords == DEFAULT_KEYWORDS
    assert settings.max_depth == 5
    assert "# 下一个键" in target.read_text(encoding="utf-8")


def test_course_directory_flow_updates_preserve_siblings_comments_and_special_values(
    tmp_path: Path,
) -> None:
    target = tmp_path / "config.yaml"
    target.write_text('course_dirs: {CSC5010: "AI #1", DDA5002: DS}  # 命名\n', encoding="utf-8")
    config_store.apply_to_file(target, "course_dirs.MDS5122", "DL: Lab #2, A")
    config_store.apply_to_file(target, "course_dirs.DDA5002", None)
    assert load_settings(target)[0].course_dirs == {
        "CSC5010": "AI #1",
        "MDS5122": "DL: Lab #2, A",
    }
    assert "# 命名" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("include", "[false]"),
        ("root", "[path]"),
        ("max_depth", "11"),
        ("max_depth", "5 # trailing"),
        ("announcements", "maybe"),
        ("keywords.lectures", "string"),
        ("course_dirs.CSC5010", "[AI]"),
    ],
)
def test_invalid_edit_keeps_file_unchanged_even_with_env_overrides(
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


def test_unset_multiline_and_block_lists_keep_only_real_comments() -> None:
    lines = ["include: [CSC5010,", "          DDA5002]  # 选课范围", "max_depth: 2"]
    config_store.unset_top_level(lines, "include")
    assert lines == ["# 选课范围", "max_depth: 2"]

    block_lines = [
        "include: # 范围",
        '  - "CSC#1"  # 第一门',
        "  - DDA5002  # 第二门",
        "# 后续配置",
        "root: ~/courses",
    ]
    config_store.unset_top_level(block_lines, "include")
    assert [line.strip() for line in block_lines] == [
        "# 范围",
        "# 第一门",
        "# 第二门",
        "# 后续配置",
        "root: ~/courses",
    ]


def test_unset_last_course_directory_keeps_empty_mapping_and_comment() -> None:
    lines = ["course_dirs: # 课程目录", "  CSC5010: AI", "include: all"]
    config_store.unset_nested(lines, "course_dirs", "CSC5010")
    assert lines == ["course_dirs: {} # 课程目录", "include: all"]


def test_bad_yaml_or_duplicate_target_not_overwritten(tmp_path: Path) -> None:
    target = tmp_path / "config.yaml"
    for original in ("include: [a\n", "include: all\ninclude: [a]\n"):
        target.write_text(original, encoding="utf-8")
        with pytest.raises(ConfigError):
            config_store.apply_to_file(target, "include", None)
        assert target.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("suffix", [",", " ,  ", " # 保留, 注释\n,"])
def test_unset_only_key_with_trailing_comma_in_flow_mapping(tmp_path: Path, suffix: str) -> None:
    target = tmp_path / "config.yaml"
    target.write_text(f"{{include: [CSC5010]{suffix}}} # 范围\n", encoding="utf-8")
    config_store.apply_to_file(target, "include", None)
    assert read_raw(target) == {}
    assert load_settings(target)[0].include == "all"
    text = target.read_text(encoding="utf-8")
    assert "# 范围" in text
    if "#" in suffix:
        assert "# 保留, 注释" in text


# ---------------------------------------------------------------- Settings 校验与分层


def test_settings_defaults() -> None:
    s = Settings()
    assert s.root == "~/courses"
    assert s.include == "all"
    assert s.max_depth == 3
    assert s.announcements is True
    assert s.course_dirs == {}


def test_settings_normalizes_scalar_include() -> None:
    """``include: CSC5010`` 归一为列表。

    ``mode="before"`` 校验器刻意接受宽松输入（标量/None），所以这里绕过静态
    类型标注，直接用 model_validate 走真实的「原始 YAML 值」路径。
    """
    assert Settings.model_validate({"include": "CSC5010"}).include == ["CSC5010"]
    assert Settings(include="all").include == "all"
    assert Settings.model_validate({"include": None}).include == "all"


def test_settings_normalizes_empty_course_dirs() -> None:
    assert Settings.model_validate({"course_dirs": None}).course_dirs == {}


@pytest.mark.parametrize("depth", [0, 11, 999])
def test_settings_rejects_out_of_range_max_depth(depth: int) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(max_depth=depth)


def test_settings_ignores_unknown_keys() -> None:
    """``extra=ignore``：旧配置里已删除的键不应导致启动失败。"""
    s = Settings.model_validate({"root": "x", "removed_key": "y"})
    assert s.root == "x"


def test_settings_resolve_root_expands_user() -> None:
    s = Settings(root="~/courses")
    assert str(s.resolve_root()).endswith("courses")
    assert not str(s.resolve_root()).startswith("~")


def test_settings_resolve_root_relative_to_config_dir(tmp_path: Path) -> None:
    cfg = tmp_path / "sub" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    s = Settings(root="courses")
    assert s.resolve_root(cfg) == (tmp_path / "sub" / "courses").resolve()


def test_load_settings_defaults_when_file_missing(tmp_path: Path) -> None:
    s, path = load_settings(tmp_path / "nope.yaml")
    assert s.root == "~/courses"
    assert path == tmp_path / "nope.yaml"


def test_load_settings_file_layer(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: D:/from-file\nmax_depth: 4\n", encoding="utf-8")
    s, _ = load_settings(cfg)
    assert s.root == "D:/from-file"
    assert s.max_depth == 4


def test_load_settings_env_beats_file(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: D:/from-file\n", encoding="utf-8")
    monkeypatch.setenv("BB_SYNC_ROOT", "E:/from-env")
    s, _ = load_settings(cfg)
    assert s.root == "E:/from-env"


def test_load_settings_cli_beats_env(tmp_path: Path, monkeypatch) -> None:
    """四层优先级最高层：CLI 参数。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: D:/from-file\n", encoding="utf-8")
    monkeypatch.setenv("BB_SYNC_ROOT", "E:/from-env")
    s, _ = load_settings(cfg, cli_overrides={"root": "F:/from-cli"})
    assert s.root == "F:/from-cli"


def test_load_settings_ignores_none_cli_overrides(tmp_path: Path) -> None:
    """Typer 的可选参数常为 None，必须忽略而不是覆盖成 None。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: D:/from-file\n", encoding="utf-8")
    s, _ = load_settings(cfg, cli_overrides={"root": None, "max_depth": None})
    assert s.root == "D:/from-file"


def test_load_settings_invalid_value_raises_config_error(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("max_depth: 999\n", encoding="utf-8")
    with pytest.raises(ConfigError) as ei:
        load_settings(cfg)
    assert "max_depth" in ei.value.hint


def test_read_raw_rejects_non_mapping(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="映射"):
        read_raw(cfg)


def test_read_raw_broken_yaml(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="格式错误"):
        read_raw(cfg)


def test_ensure_config_file_is_idempotent(tmp_path: Path) -> None:
    target = tmp_path / ".bb-sync" / "config.yaml"
    assert ensure_config_file(target) is True
    assert target.read_text(encoding="utf-8") == DEFAULT_CONFIG_TEXT
    assert ensure_config_file(target) is False


def test_default_config_text_is_parseable() -> None:
    """默认配置必须能被自己解析成合法 Settings（防止模板写错）。"""
    import yaml

    data = yaml.safe_load(DEFAULT_CONFIG_TEXT)
    s = Settings.model_validate(data)
    assert s.max_depth == 3
    assert set(s.keywords) == {"assignments", "tutorials", "lectures"}


def test_config_target_prefers_explicit(tmp_path: Path) -> None:
    assert config_target(str(tmp_path / "x.yaml")) == tmp_path / "x.yaml"


def test_config_target_prefers_cwd(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: x\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert config_target() == cfg


# ---------------------------------------------------------------- 下载根目录


def test_ensure_root_directory_creates_nested_path(tmp_path: Path) -> None:
    from bb_sync.core.service import ensure_root_directory

    target = tmp_path / "nested" / "courses"
    assert ensure_root_directory(target) is True
    assert target.is_dir()
    assert ensure_root_directory(target) is False


def test_ensure_root_directory_reports_unavailable_drive(tmp_path: Path, monkeypatch) -> None:
    from bb_sync.core import service

    target = tmp_path / "courses"
    monkeypatch.setattr(service, "_drive_available", lambda root: False)

    with pytest.raises(ConfigError, match="磁盘不可用"):
        service.ensure_root_directory(target)
    assert not target.exists()


def test_macos_unmounted_volume_is_unavailable(monkeypatch) -> None:
    """macOS 的 /Volumes/<名称> 未挂载时，不应在 /Volumes 下误建普通目录。"""
    from bb_sync.core import service

    monkeypatch.setattr(service.sys, "platform", "darwin")
    root = Path("/Volumes/bb-sync-never-mounted/courses")

    assert service._drive_available(root) is False
