"""核心配置、输出通道、CLI 帮助与仓库卫生修复的回归测试。"""

from __future__ import annotations

import importlib
import io
import sys
from pathlib import Path

import pytest
import yaml

from bb_sync import paths
from bb_sync.cli import SUBCOMMANDS, _build_cli
from bb_sync.core.config import (
    DEFAULT_KEYWORDS,
    Settings,
    config_target,
    load_or_init_settings,
    load_settings,
)
from bb_sync.core.errors import ConfigError, EnvironmentError_
from bb_sync.core.output import (
    STYLE_ACCENT,
    STYLE_ERROR,
    STYLE_HEADING,
    STYLE_MUTED,
    STYLE_SUCCESS,
    STYLE_WARN,
    Console,
)

# ---------------------------------------------------------------- Settings 深拷贝与环境变量解析


def test_settings_keywords_default_is_deep_copied() -> None:
    """修改实例的 keywords 列表不得污染模块级 DEFAULT_KEYWORDS 或其他实例。"""
    before = {k: list(v) for k, v in DEFAULT_KEYWORDS.items()}
    first = Settings()
    first.keywords["assignments"].append("mutated-keyword")
    first.keywords["extra"] = ["other"]

    second = Settings()
    assert before == DEFAULT_KEYWORDS
    assert second.keywords == before
    assert "mutated-keyword" not in second.keywords["assignments"]
    assert "extra" not in second.keywords


def test_env_overrides_support_all_six_settings_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全部 6 个配置项均可通过 BB_SYNC_<KEY> 生效，复合类型按 YAML 解析。"""
    monkeypatch.setenv("BB_SYNC_ROOT", "~/University/courses")
    monkeypatch.setenv("BB_SYNC_INCLUDE", "[CSC5010, DDA5002]")
    monkeypatch.setenv("BB_SYNC_COURSE_DIRS", "{CSC5010: AI, DDA5002: Opt}")
    monkeypatch.setenv(
        "BB_SYNC_KEYWORDS",
        "{assignments: [hw], tutorials: [lab], lectures: [slides]}",
    )
    monkeypatch.setenv("BB_SYNC_ANNOUNCEMENTS", "false")
    monkeypatch.setenv("BB_SYNC_MAX_DEPTH", "6")

    settings, _ = load_settings(tmp_path / "missing.yaml")

    assert settings.root == "~/University/courses"
    assert settings.include == ["CSC5010", "DDA5002"]
    assert settings.course_dirs == {"CSC5010": "AI", "DDA5002": "Opt"}
    assert settings.keywords == {
        "assignments": ["hw"],
        "tutorials": ["lab"],
        "lectures": ["slides"],
    }
    assert settings.announcements is False
    assert settings.max_depth == 6


@pytest.mark.parametrize(
    "raw_root",
    [
        "~/courses",
        r"C:\Users\student\courses",
        "12345",
        "true",
        "all",
    ],
)
def test_env_override_keeps_str_fields_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_root: str
) -> None:
    """纯字符串字段（root）不得经 YAML 转换，避免路径或数字串被改写。"""
    monkeypatch.setenv("BB_SYNC_ROOT", raw_root)
    settings, _ = load_settings(tmp_path / "missing.yaml")
    assert settings.root == raw_root


@pytest.mark.parametrize(
    ("raw_include", "expected"),
    [
        ("all", "all"),
        ("CSC5010", ["CSC5010"]),
        ("[CSC5010, MDS5122]", ["CSC5010", "MDS5122"]),
        ("", "all"),
    ],
)
def test_env_override_include_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_include: str,
    expected: str | list[str],
) -> None:
    monkeypatch.setenv("BB_SYNC_INCLUDE", raw_include)
    settings, _ = load_settings(tmp_path / "missing.yaml")
    assert settings.include == expected


@pytest.mark.parametrize(
    ("env_key", "raw_value"),
    [
        ("BB_SYNC_COURSE_DIRS", "{CSC5010: AI"),
        ("BB_SYNC_INCLUDE", "[CSC5010, DDA5002"),
        ("BB_SYNC_KEYWORDS", "{assignments: [unclosed"),
    ],
)
def test_env_override_invalid_yaml_raises_config_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    raw_value: str,
) -> None:
    """非法的复合环境变量值应抛出语义化 ConfigError。"""
    monkeypatch.setenv(env_key, raw_value)
    with pytest.raises(ConfigError, match=env_key):
        load_settings(tmp_path / "missing.yaml")


def test_env_override_wrong_type_raises_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合法 YAML 但字段类型不匹配时应抛出 ConfigError。"""
    monkeypatch.setenv("BB_SYNC_COURSE_DIRS", "[not, a, mapping]")
    with pytest.raises(ConfigError) as excinfo:
        load_settings(tmp_path / "missing.yaml")
    assert "course_dirs" in excinfo.value.hint


# ---------------------------------------------------------------- config path 输出通道


def test_config_path_uses_console_print_raw(cli, monkeypatch: pytest.MonkeyPatch) -> None:
    """``config path`` 必须走 Console.print_raw，避免绕过统一输出通道。"""
    seen: list[str] = []
    original = Console.print_raw

    def spy_print_raw(self: Console, text: str) -> None:
        seen.append(text)
        original(self, text)

    monkeypatch.setattr(Console, "print_raw", spy_print_raw)

    plain = cli(["config", "path"])
    assert plain.exit_code == 0
    assert plain.stderr == ""
    assert len(seen) == 1
    assert plain.stdout.strip() == seen[0]

    json_mode = cli(["--json", "config", "path"])
    assert json_mode.exit_code == 0
    assert json_mode.stderr == ""
    assert len(seen) == 2
    assert json_mode.stdout.strip() == seen[1]


def test_config_path_does_not_wrap_long_path(cli, tmp_path: Path) -> None:
    """长路径经 Console.print_raw 输出时仍保持单行，不被折行截断。"""
    deep = tmp_path / ("segment_" * 15) / "config.yaml"
    result = cli(["--config", str(deep), "config", "path"])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [str(deep)]


# ---------------------------------------------------------------- conftest cli 断线转换


def test_cli_fixture_maps_target_closed_to_environment_error(
    cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``cli`` 装置与真实 ``main()`` 一致：将 Playwright 断线转为退出码 7。"""
    from bb_sync.core import service

    fake_closed = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )

    def _boom(_options):
        raise fake_closed("Target browser has been closed")

    monkeypatch.setattr(service, "run_sync", _boom)

    result = cli(["run"])
    assert result.exit_code == 7
    assert result.stdout == ""
    assert isinstance(result.exception, EnvironmentError_)
    assert "浏览器在命令执行途中被关闭" in result.stderr
    assert "不要手动关闭" in result.stderr


# ---------------------------------------------------------------- output 色板与 RichConsole 缓存


def test_console_caches_rich_instances_and_invalidates_on_env_or_stream_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """相同流与环境下复用 RichConsole；流、NO_COLOR 或 json_mode 变化时重建。"""
    monkeypatch.delenv("NO_COLOR", raising=False)
    console = Console()

    out_first = console._out
    err_first = console._err
    assert console._out is out_first
    assert console._err is err_first

    # 切换流时失效
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    out_stream = console._out
    err_stream = console._err
    assert out_stream is not out_first
    assert err_stream is not err_first
    assert console._out is out_stream
    assert console._err is err_stream

    # 切换 NO_COLOR 时失效并生效
    monkeypatch.setenv("NO_COLOR", "1")
    out_no_color = console._out
    err_no_color = console._err
    assert out_no_color is not out_stream
    assert err_no_color is not err_stream
    assert out_no_color.no_color is True
    assert err_no_color.no_color is True

    # 切换 json_mode 时仅重建 _out
    monkeypatch.delenv("NO_COLOR", raising=False)
    out_normal = console._out
    console.json_mode = True
    out_json = console._out
    assert out_json is not out_normal
    assert out_json.no_color is True


def test_console_methods_use_palette_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    """诊断输出方法使用模块内 STYLE_* 常量，且始终关闭 markup。"""
    calls: list[tuple[str, str | None, bool]] = []

    class _FakeRich:
        def print(
            self,
            message: str,
            *,
            style: str | None = None,
            markup: bool = True,
            highlight: bool = True,
        ) -> None:
            calls.append((message, style, markup))

    console = Console(verbose=True)
    monkeypatch.setattr(Console, "_err", property(lambda self: _FakeRich()))

    console.step("step msg")
    console.success("ok msg")
    console.warn("warn msg")
    console.error("err msg")
    console.hint("hint msg")
    console.debug("debug msg")

    assert calls == [
        ("step msg", f"{STYLE_HEADING} {STYLE_ACCENT}", False),
        ("✓ ok msg", STYLE_SUCCESS, False),
        ("! warn msg", STYLE_WARN, False),
        ("✗ err msg", STYLE_ERROR, False),
        ("  → hint msg", STYLE_MUTED, False),
        ("[debug] debug msg", STYLE_MUTED, False),
    ]


# ---------------------------------------------------------------- 配置定位与自动初始化共享逻辑


def test_config_target_delegates_to_find_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``config_target`` 在无显式参数时与 ``paths.find_config_file`` 保持单一事实来源。"""
    home_cfg = paths.BB_SYNC_HOME / paths.CONFIG_NAME
    assert config_target() == paths.find_config_file() == home_cfg

    cwd_cfg = tmp_path / paths.CONFIG_NAME
    cwd_cfg.write_text("root: ~/courses\n", encoding="utf-8")
    assert config_target() == paths.find_config_file() == cwd_cfg

    explicit = tmp_path / "custom.yaml"
    assert config_target(str(explicit)) == explicit


def test_load_or_init_settings_creates_once_and_rejects_missing_explicit(
    config_file: Path, tmp_path: Path
) -> None:
    """未指定 --config 且文件缺失时自动生成默认配置；显式 --config 缺失时直接报错。"""
    assert not config_file.exists()

    settings, path, created = load_or_init_settings(cli_overrides={"root": "D:/override"})
    assert created is True
    assert path == config_file
    assert config_file.exists()
    assert settings.root == "D:/override"

    _, path_again, created_again = load_or_init_settings()
    assert created_again is False
    assert path_again == config_file

    missing = tmp_path / "does-not-exist.yaml"
    with pytest.raises(ConfigError, match="未找到配置文件"):
        load_or_init_settings(str(missing))


def test_run_and_due_share_auto_init_and_missing_explicit_behavior(
    cli, config_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run`` 与 ``due`` 均在缺省配置不存在时自动初始化，显式 --config 缺失时退出码 4。"""
    from bb_sync.blackboard.models import DueStats, SyncStats
    from bb_sync.core import service

    monkeypatch.setattr(service, "run_sync", lambda options: SyncStats())
    monkeypatch.setattr(
        service,
        "run_due",
        lambda options: DueStats(path=str(options.root / "due.md")),
    )

    missing = tmp_path / "nope.yaml"
    assert cli(["--config", str(missing), "run"]).exit_code == 4
    assert cli(["--config", str(missing), "due"]).exit_code == 4

    res_run = cli(["run"])
    assert res_run.exit_code == 0
    assert config_file.exists()
    assert "已生成默认配置" in res_run.stderr

    config_file.unlink()
    res_due = cli(["due"])
    assert res_due.exit_code == 0
    assert config_file.exists()
    assert "已生成默认配置" in res_due.stderr


# ---------------------------------------------------------------- 多行 HELP、死代码清理与示例配置


def test_root_help_keeps_short_summary_after_loading_subcommand() -> None:
    """加载多行 HELP 子命令后，根帮助仍显示 SUBCOMMANDS 中的简短摘要。"""
    import click

    root = _build_cli()
    ctx = click.Context(root, info_name="bb-sync")

    run_cmd = root.get_command(ctx, "run")
    assert run_cmd is not None
    assert run_cmd.help is not None
    assert "示例：" in run_cmd.help
    assert "bb-sync --json run" in run_cmd.help
    assert "bb-sync run --json" not in run_cmd.help
    assert run_cmd.short_help == SUBCOMMANDS["run"][1]

    status_cmd = root.get_command(ctx, "status")
    assert status_cmd is not None
    assert status_cmd.help is not None
    assert "bb-sync --json status --course CSC5010" in status_cmd.help
    assert "bb-sync status --course CSC5010 --json" not in status_cmd.help

    root_help = root.get_help(ctx)
    assert SUBCOMMANDS["run"][1] in root_help
    assert "示例：" not in root_help


def test_dead_register_and_subcommand_symbols_removed() -> None:
    """旧 register() 与未使用的 SUBCOMMAND 死代码已清理。"""
    for mod_name in ("auth", "browser", "config"):
        mod = importlib.import_module(f"bb_sync.commands.{mod_name}")
        assert not hasattr(mod, "register")

    for mod_name in ("run", "due", "status", "submit", "doctor"):
        mod = importlib.import_module(f"bb_sync.commands.{mod_name}")
        assert not hasattr(mod, "SUBCOMMAND")

    doctor_mod = importlib.import_module("bb_sync.commands.doctor")
    assert "Node" not in (doctor_mod.doctor_cmd.__doc__ or "")


def test_root_config_example_is_valid_and_generic() -> None:
    """仓库根目录使用通用 config.example.yaml，不再包含个人配置 config.yaml。"""
    repo_root = Path(__file__).resolve().parents[1]
    example = repo_root / "config.example.yaml"
    assert example.exists()

    raw = yaml.safe_load(example.read_text(encoding="utf-8"))
    settings = Settings.model_validate(raw)
    assert settings.root == "~/courses"

    gitignore = (repo_root / ".gitignore").read_text(encoding="utf-8")
    assert "/config.yaml" in gitignore.splitlines()
