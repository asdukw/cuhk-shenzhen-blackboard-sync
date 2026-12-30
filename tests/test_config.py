"""配置分层、默认值、校验与下载目录可用性。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bb_sync.core.config import (
    DEFAULT_CONFIG_TEXT,
    Settings,
    config_target,
    ensure_config_file,
    load_settings,
    read_raw,
)
from bb_sync.core.errors import (
    ConfigError,
)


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


def test_ensure_root_directory_creates_nested_path(tmp_path: Path) -> None:
    from bb_sync.core.service import ensure_root_directory

    target = tmp_path / "nested" / "courses"
    assert ensure_root_directory(target) is True
    assert target.is_dir()
    assert ensure_root_directory(target) is False


def test_ensure_root_directory_reports_unavailable_drive(tmp_path: Path, monkeypatch) -> None:
    from bb_sync.core import service, sync_files

    target = tmp_path / "courses"
    monkeypatch.setattr(sync_files, "drive_available", lambda root: False)

    with pytest.raises(ConfigError, match="磁盘不可用"):
        service.ensure_root_directory(target)
    assert not target.exists()


def test_macos_unmounted_volume_is_unavailable(monkeypatch) -> None:
    """macOS 的 /Volumes/<名称> 未挂载时，不应在 /Volumes 下误建普通目录。"""
    import sys

    from bb_sync.core import sync_files

    monkeypatch.setattr(sys, "platform", "darwin")
    root = Path("/Volumes/bb-sync-never-mounted/courses")

    assert sync_files.drive_available(root) is False
