"""CLI 端到端测试：把整条 Typer/Click 命令链在进程内跑一遍。

这些用例替代了此前手工执行的全量回归，覆盖三类「改坏了会立刻致残」的契约：

1. **命令行契约**：``--version`` / ``-h`` / 无参数 / 未知命令 / 未知选项 的行为与退出码
2. **输出契约**：stdout 只放结果（``--json`` 时是唯一一个 JSON 文档），诊断走 stderr
3. **配置契约**：``config set/get/unset/show`` 的读写与注释保留

全部离线：不登录、不下载、不起浏览器。数据类命令（run / course list / doctor）
只断言「参数解析与错误分支」，不触发真实 IO。

退出码经 ``cli`` 装置映射为**进程级**语义值（与 ``bb-sync`` 真实退出码一致）。
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path

import pytest
from click._compat import strip_ansi

# ---------------------------------------------------------------- 基础命令契约


def test_version_exit_zero(cli) -> None:
    """``--version`` 走 stdout，退出码 0。"""
    result = cli(["--version"])
    assert result.exit_code == 0
    assert result.stdout.startswith("bb-sync ")
    assert result.stderr == ""


def test_no_args_prints_help_and_exit_zero(cli) -> None:
    """无参数 = 显示帮助 + 退出码 0（不用 Click 默认的 2）。"""
    result = cli([])
    assert result.exit_code == 0
    assert "Usage" in result.stdout or "用法" in result.stdout
    for name in (
        "run",
        "due",
        "doctor",
        "config",
        "auth",
        "course",
        "sis",
        "submit",
        "status",
        "grades",
        "cte",
        "skill",
        "browser",
    ):
        assert name in result.stdout


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_flags(cli, flag: str) -> None:
    result = cli([flag])
    assert result.exit_code == 0
    assert "bb-sync" in result.stdout


def test_root_help_lists_subcommands_without_importing_them(cli) -> None:
    """根帮助的命令列表来自本地元信息，不应把命令模块导进来。

    这是冷启动优化的回归防线：一旦有人在 ``format_commands`` 里做了真实导入
    （例如为了取 help 文本而 import 命令模块），playwright/pydantic 会被拖进来。
    """
    import sys

    for mod in [m for m in sys.modules if m.startswith("bb_sync.commands")]:
        del sys.modules[mod]
    result = cli(["--help"])
    assert result.exit_code == 0
    leaked = [m for m in sys.modules if m.startswith("bb_sync.commands")]
    assert leaked == [], f"根帮助不应导入命令模块，实际导入了：{leaked}"


class _FakeTTY(io.TextIOBase):
    """伪终端：只把 ``isatty()`` 报成 True。

    Click 的 ``echo`` 依据 ``isatty`` 决定要不要剥掉 ANSI，所以不必给命令传
    ``color=``——把 stdout 换成这个流，就等于告诉 Click「输出到了终端」。
    """

    def __init__(self, sink: io.StringIO) -> None:
        super().__init__()
        self._sink = sink

    def isatty(self) -> bool:
        return True

    def write(self, s: str) -> int:
        self._sink.write(s)
        return len(s)

    def flush(self) -> None:
        pass


def _run_main(args: list[str], monkeypatch: pytest.MonkeyPatch, *, tty: bool) -> str:
    """在进程内跑一次 ``main()``，返回 stdout（stderr 丢弃）。

    刻意走 ``main()`` 而不是 CliRunner：彩色与否取决于 ``isatty``，只有真实
    的 stdout 对象才能体现出来。
    """
    from bb_sync.cli import main

    sink = io.StringIO()
    monkeypatch.setattr(sys, "stdout", _FakeTTY(sink) if tty else sink)
    monkeypatch.setattr(sys, "argv", ["bb-sync", *args])
    # 走 standalone_mode=False：根命令的 help 是「返回退出码」而非抛 SystemExit，
    # 只有 Typer 子命令那条路才会抛，两种都容忍。
    with contextlib.suppress(SystemExit):
        main()
    return sink.getvalue()


#: 覆盖根帮助、扁平命令、命令组与组内子命令四层
_HELP_ARGS = ([], ["--help"], ["run", "--help"], ["config", "--help"], ["config", "set", "--help"])


@pytest.mark.parametrize("args", _HELP_ARGS)
def test_help_has_no_ansi_when_piped(args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """管道 / 重定向下 help 是纯文本：脚本里 grep 帮助内容不该被转义序列干扰。"""
    assert "\x1b[" not in _run_main(args, monkeypatch, tty=False)


@pytest.mark.parametrize("args", _HELP_ARGS)
def test_help_is_colored_on_a_tty(args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """终端下 help 上色，且剥离转义后与管道版本逐字一致——列对齐没被样式破坏。

    这是彩色 formatter 的核心契约：Click ≥8.4 的 ``term_len`` / ``wrap_text``
    按「剥离 ANSI 后的可见宽度」排版，所以往缓冲里插转义序列不影响对齐。
    """
    colored = _run_main(args, monkeypatch, tty=True)
    plain = _run_main(args, monkeypatch, tty=False)
    assert "\x1b[" in colored, f"{args} 在终端下应带 ANSI 样式"
    assert strip_ansi(colored).rstrip() == plain.rstrip()


def test_help_does_not_import_rich(cli) -> None:
    """``--help`` 不得导入 rich。

    Typer 默认会用自带的 Rich 面板渲染子命令帮助，那既把 rich（约 45 ms）拖进
    冷启动路径，又会二次处理我们注入的转义序列（``\x1b`` 被吃掉、只剩字面量
    ``[1m``）。``cli._as_click_group`` 统一关掉了它，这条用例守住这个决定。
    """
    for mod in [m for m in sys.modules if m == "rich" or m.startswith("rich.")]:
        del sys.modules[mod]
    result = cli(["--help"])
    assert result.exit_code == 0
    leaked = [m for m in sys.modules if m == "rich" or m.startswith("rich.")]
    assert leaked == [], f"根帮助不应导入 rich，实际导入了：{leaked}"


@pytest.mark.parametrize("args", _HELP_ARGS)
def test_builtin_option_text_is_chinese(args: list[str], cli) -> None:
    """Click 自带的 ``-h, --help`` / ``--version`` 说明也走中文。

    这两条文案是 Click 硬编码的英文（``Show this message and exit.`` 等），
    与项目其余中文说明不一致，``core.help._localize_help_option`` 负责改写。
    """
    result = cli(args)
    assert result.exit_code == 0
    assert "显示帮助并退出" in result.stdout
    assert "Show this message and exit." not in result.stdout


def test_version_option_text_is_chinese(cli) -> None:
    """``--version`` 的说明同样本地化（只有根命令有这个选项）。"""
    result = cli(["--help"])
    assert "显示版本并退出" in result.stdout
    assert "Show the version and exit." not in result.stdout


def test_unknown_command_exits_two(cli) -> None:
    """未知命令 → 用法错误，退出码 2，消息走 stderr。"""
    result = cli(["definitely-not-a-command"])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "No such command" in result.stderr or "Error" in result.stderr


def test_unknown_option_exits_two_without_traceback(cli) -> None:
    """未知选项 → 退出码 2 且**不打印堆栈**。

    这曾是一个真实回归：Typer ≥0.27 自带一份 ``_click``，其异常不继承官方
    ``click.ClickException``，导致兜底分支既打堆栈又返回 1。
    """
    result = cli(["--definitely-not-an-option"])
    assert result.exit_code == 2
    assert "Traceback" not in result.stderr
    assert "No such option" in result.stderr


def test_missing_required_argument_exits_two(cli) -> None:
    """``config set`` 缺参数 → 用法错误 2。"""
    result = cli(["config", "set", "root"])
    assert result.exit_code == 2
    assert "Traceback" not in result.stderr


# ---------------------------------------------------------------- 子命令结构


@pytest.mark.parametrize(
    "args",
    [
        ["run", "--help"],
        ["due", "--help"],
        ["doctor", "--help"],
        ["config", "--help"],
        ["auth", "--help"],
        ["course", "--help"],
        ["browser", "--help"],
    ],
)
def test_subcommand_help_exits_zero(cli, args: list[str]) -> None:
    result = cli(args)
    assert result.exit_code == 0
    assert "Usage" in result.stdout or "用法" in result.stdout


@pytest.mark.parametrize(
    ("args", "expected_snippet"),
    [
        (["run", "--help"], "bb-sync --json run"),
        (["due", "--help"], "bb-sync --json due"),
        (["status", "--help"], "bb-sync --json status --course CSC5010"),
        (["submit", "--help"], "bb-sync submit --url"),
        (["sis", "--help"], "bb-sync sis course MDS5111"),
        (["cte", "--help"], "bb-sync cte --dry-run"),
    ],
)
def test_subcommand_help_shows_multiline_examples(
    cli, args: list[str], expected_snippet: str
) -> None:
    """子命令帮助应保留模块定义的多行说明与示例段落。"""
    result = cli(args)
    assert result.exit_code == 0
    assert "示例：" in result.stdout
    assert expected_snippet in result.stdout


def test_course_list_help_shows_list(cli) -> None:
    """``course list`` 必须是两级形态，而不是被折叠成 ``course``。

    回归点：app 里只有一条与 app 同名的命令时，Typer 会把它折叠成单条命令，
    于是 ``course list`` 里的 ``list`` 会被当成多余参数报 UsageError。
    """
    result = cli(["course", "--help"])
    assert result.exit_code == 0
    assert "list" in result.stdout


def test_browser_status_is_offline_and_json_clean(cli) -> None:
    """``browser status`` 只读本地状态文件：没有实例时如实说「未运行」。"""
    result = cli(["--json", "browser", "status"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["running"] is False
    assert payload["port"] is None


def test_browser_stop_reports_no_instance(cli) -> None:
    """没有实例在跑时 ``browser stop`` 正常结束，不报错。"""
    result = cli(["--json", "browser", "stop"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"stopped": False}


def test_browser_status_reports_running_instance(cli, monkeypatch) -> None:
    """实例在跑时状态走得通，且详细信息只出现在 stderr（人读）/ JSON（脚本）。"""
    from bb_sync.browser import launcher
    from bb_sync.commands import browser as browser_cmd

    session = launcher.Session(
        launcher.Browser("chrome", Path("C:/fake/chrome.exe")),
        1234,
        "ws://127.0.0.1:1234/devtools/browser/x",
        headed=False,
    )
    monkeypatch.setattr(browser_cmd.launcher, "current_session", lambda: session)

    result = cli(["--json", "browser", "status"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "running": True,
        "browser": "chrome",
        "executable": str(Path("C:/fake/chrome.exe")),
        "mode": "headless",
        "port": 1234,
        "profile": str(launcher.PROFILE_ROOT / "chrome"),
    }
    assert result.stderr == ""


def test_due_command_emits_json_and_passes_filters(cli, config_file: Path, monkeypatch) -> None:
    """``due`` 复用课程过滤与 root 解析，并输出可脚本消费的结果。"""
    from bb_sync.blackboard.models import DueStats
    from bb_sync.core import service

    config_file.write_text("root: ~/courses\ninclude: all\n", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_run_due(options):
        captured["root"] = options.root
        captured["courses"] = options.courses
        return DueStats(path=str(options.root / "due.md"), courses=["CSC5010"])

    monkeypatch.setattr(service, "run_due", fake_run_due)
    output_root = config_file.parent / "due-output"

    result = cli(["--json", "due", "--course", "CSC5010", "--root", str(output_root)])

    assert result.exit_code == 0
    assert captured == {"root": output_root, "courses": ["CSC5010"]}
    payload = json.loads(result.stdout)
    assert payload["path"] == str(output_root / "due.md")
    assert payload["courses"] == ["CSC5010"]
    assert payload["announcement_failed"] == 0


def test_run_keep_open_flag_reaches_service(cli, config_file: Path, monkeypatch) -> None:
    """``--keep-open`` 必须传到底层选项；不传时是默认的「跑完自动关」。"""
    from bb_sync.blackboard.models import SyncStats
    from bb_sync.core import service

    config_file.write_text("root: ~/courses\ninclude: all\n", encoding="utf-8")
    seen: list[bool] = []

    def fake_run_sync(options):
        seen.append(options.keep_open)
        return SyncStats()

    monkeypatch.setattr(service, "run_sync", fake_run_sync)

    assert cli(["--json", "run"]).exit_code == 0
    assert cli(["--json", "run", "--keep-open"]).exit_code == 0
    assert seen == [False, True]


def test_run_json_lists_new_files(cli, config_file: Path, monkeypatch) -> None:
    """``--json run`` 要带上本次新落盘的文件，脚本才知道多了哪些。"""
    from bb_sync.blackboard.models import SavedFile, SyncStats
    from bb_sync.core import service

    config_file.write_text("root: ~/courses\ninclude: all\n", encoding="utf-8")
    saved = SavedFile(
        "CSC5010", "lectures", "lectures/Lec 1.pdf", "C:/courses/CSC5010/lectures/Lec 1.pdf"
    )

    monkeypatch.setattr(service, "run_sync", lambda options: SyncStats(downloaded=1, files=[saved]))
    result = cli(["--json", "run"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["downloaded"] == 1
    assert payload["files"] == [
        {
            "course": "CSC5010",
            "category": "lectures",
            "name": "lectures/Lec 1.pdf",
            "path": "C:/courses/CSC5010/lectures/Lec 1.pdf",
        }
    ]


def test_keep_open_documented_in_help(cli) -> None:
    """跑完自动关是默认行为，保留浏览器必须有显式开关且出现在帮助里。"""
    for args in (["run", "--help"], ["due", "--help"], ["course", "list", "--help"]):
        result = cli(args)
        assert result.exit_code == 0
        assert "--keep-open" in result.stdout


def test_config_subcommands_present(cli) -> None:
    result = cli(["config", "--help"])
    assert result.exit_code == 0
    for sub in ("path", "init", "show", "get", "set", "unset"):
        assert sub in result.stdout


def test_auth_subcommands_present(cli) -> None:
    result = cli(["auth", "--help"])
    assert result.exit_code == 0
    for sub in ("login", "logout", "status"):
        assert sub in result.stdout


# ---------------------------------------------------------------- config 全链路


def test_config_path_prints_path_to_stdout(cli) -> None:
    result = cli(["config", "path"])
    assert result.exit_code == 0
    assert result.stdout.strip().endswith("config.yaml")


def test_config_init_creates_file(cli, config_file: Path) -> None:
    result = cli(["config", "init"])
    assert result.exit_code == 0
    assert config_file.exists()
    # 幂等：再跑一次不报错
    again = cli(["config", "init"])
    assert again.exit_code == 0


def test_config_init_json_shape(cli) -> None:
    """``--json`` 必须放在子命令**之前**，stdout 是唯一一个 JSON 文档。"""
    result = cli(["--json", "config", "init"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["created"] is True
    assert payload["path"].endswith("config.yaml")


def test_config_set_then_get_roundtrip(cli) -> None:
    assert cli(["config", "init"]).exit_code == 0
    assert cli(["config", "set", "root", "D:/courses"]).exit_code == 0

    result = cli(["--json", "config", "get", "root"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == "D:/courses"


def test_config_edit_uses_macos_default_text_editor(cli, monkeypatch) -> None:
    """macOS 未设置 EDITOR 时，用 open -t 交给系统默认文本编辑器。"""
    import bb_sync.commands.config as config_cmd

    calls: list[list[str]] = []
    monkeypatch.setattr(config_cmd.sys, "platform", "darwin")
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.setattr(config_cmd.subprocess, "call", lambda args: calls.append(args))

    result = cli(["config", "edit"])

    assert result.exit_code == 0
    assert len(calls) == 1
    assert calls[0][:2] == ["open", "-t"]
    assert calls[0][2].endswith("config.yaml")


def test_config_set_root_syncs_home_config(cli, config_file: Path) -> None:
    """修改 root 时同步用户级配置，保证换目录运行也生效。"""
    project = Path.cwd() / "config.yaml"
    project.write_text("root: D:/old\n", encoding="utf-8")

    result = cli(["--json", "config", "set", "root", "D:/courses"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["path"] == str(project)
    assert payload["synced_path"] == str(config_file)
    assert "root: D:/courses" in project.read_text(encoding="utf-8")
    assert "root: D:/courses" in config_file.read_text(encoding="utf-8")


def test_config_set_root_uses_home_when_no_project_config(cli, config_file: Path) -> None:
    """没有项目配置时只写用户级配置，不应产生多余的同步声明。"""
    result = cli(["--json", "config", "set", "root", "D:/courses"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["path"] == str(config_file)
    assert "synced_path" not in payload
    assert "root: D:/courses" in config_file.read_text(encoding="utf-8")


def test_config_set_relative_root_syncs_absolute_home_value(
    cli, config_file: Path, tmp_path: Path
) -> None:
    """相对 root 在不同配置文件里基准不同，同步时必须转为绝对路径。"""
    project = Path.cwd() / "config.yaml"
    project.write_text("root: D:/old\n", encoding="utf-8")

    result = cli(["--json", "config", "set", "root", "downloads"])

    assert result.exit_code == 0
    expected = str((tmp_path / "downloads").resolve())
    assert "root: downloads" in project.read_text(encoding="utf-8")
    assert f"root: {expected}" in config_file.read_text(encoding="utf-8")


def test_config_set_root_can_disable_home_sync(cli, config_file: Path) -> None:
    """显式的 --no-sync-home 只改当前生效文件。"""
    project = Path.cwd() / "config.yaml"
    project.write_text("root: D:/old\n", encoding="utf-8")

    result = cli(["--json", "config", "set", "root", "D:/courses", "--no-sync-home"])

    assert result.exit_code == 0
    assert "synced_path" not in json.loads(result.stdout)
    assert not config_file.exists()


def test_config_unset_root_syncs_home_config(cli, config_file: Path) -> None:
    """删除 root 时也同步用户级配置，避免旧默认目录残留。"""
    project = Path.cwd() / "config.yaml"
    project.write_text("root: D:/old\n", encoding="utf-8")
    config_file.write_text("root: D:/old\n", encoding="utf-8")

    result = cli(["--json", "config", "unset", "root"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["synced_path"] == str(config_file)
    assert "root:" not in project.read_text(encoding="utf-8")
    assert "root:" not in config_file.read_text(encoding="utf-8")


def test_config_set_non_root_does_not_create_home_config(cli, config_file: Path) -> None:
    """只有 root 需要同步用户级配置，其它键保持原有局部行为。"""
    project = Path.cwd() / "config.yaml"
    project.write_text("max_depth: 3\n", encoding="utf-8")

    result = cli(["--json", "config", "set", "max_depth", "5"])

    assert result.exit_code == 0
    assert "synced_path" not in json.loads(result.stdout)
    assert not config_file.exists()


def test_config_set_preserves_comments(cli, config_file: Path) -> None:
    """行级写入必须保留用户手写的注释（config_store 的核心价值）。"""
    assert cli(["config", "init"]).exit_code == 0
    before = config_file.read_text(encoding="utf-8")
    assert "# bb-sync 配置" in before

    cli(["config", "set", "root", "D:/courses"])
    after = config_file.read_text(encoding="utf-8")
    assert "# bb-sync 配置" in after
    assert "root: D:/courses" in after


def test_config_set_nested_key(cli) -> None:
    assert cli(["config", "init"]).exit_code == 0
    result = cli(["config", "set", "course_dirs.CSC5010", "CSC5010_AI"])
    assert result.exit_code == 0

    got = cli(["--json", "config", "get", "course_dirs.CSC5010"])
    assert got.exit_code == 0
    assert json.loads(got.stdout) == "CSC5010_AI"


def test_config_set_root_with_hash_and_colon_roundtrips_via_cli(cli, config_file: Path) -> None:
    """含 `` #`` 的 Windows 路径经 CLI 写入并回读时不得被截断，同时保留注释与未知键。"""
    config_file.write_text(
        "# 用户备注\nroot: ~/courses  # 行尾注释\ncustom_note: keep-me\n",
        encoding="utf-8",
    )
    raw = r"C:\Temp\my courses #1"
    res = cli(["config", "set", "root", raw])
    assert res.exit_code == 0

    got = cli(["--json", "config", "get", "root"])
    assert got.exit_code == 0
    assert json.loads(got.stdout) == raw

    text = config_file.read_text(encoding="utf-8")
    assert "# 用户备注" in text
    assert "# 行尾注释" in text
    assert "custom_note: keep-me" in text


def test_config_set_relative_root_with_hash_syncs_home(cli, config_file: Path) -> None:
    from bb_sync.core.config import load_settings

    project = Path.cwd() / "config.yaml"
    project.write_text("root: old\n", encoding="utf-8")
    result = cli(["config", "set", "root", "Study #1"])
    assert result.exit_code == 0
    for path in (project, config_file):
        assert load_settings(path)[0].resolve_root(path) == (project.parent / "Study #1").resolve()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("include", "[CSC5010, DDA5002]"),
        ("course_dirs", "{CSC5010: AI}"),
        ("keywords", "{lectures: [custom]}"),
        ("announcements", "false"),
        ("max_depth", "5"),
        ("retired", "[CSC1001]"),
        ("stale_days", "0"),
    ],
)
def test_config_unset_restores_field_default_via_cli(
    cli, config_file: Path, key: str, value: str
) -> None:
    from bb_sync.core.config import Settings

    config_file.write_text(f"root: ~/courses\n{key}: {value}\n", encoding="utf-8")
    assert cli(["config", "unset", key]).exit_code == 0
    shown = cli(["--json", "config", "show"])
    assert shown.exit_code == 0
    assert json.loads(shown.stdout) == Settings().model_dump(mode="json")


def test_config_unset_repairs_legacy_include_and_bad_value_does_not_create_file(
    cli, config_file: Path
) -> None:
    bad = cli(["--json", "config", "set", "max_depth", "99"])
    assert bad.exit_code == 4
    assert bad.stdout == ""
    assert not config_file.exists()

    config_file.write_text("include: {}\n", encoding="utf-8")
    assert cli(["config", "get", "include"]).exit_code == 4
    assert cli(["config", "unset", "include"]).exit_code == 0
    got = cli(["--json", "config", "get", "include"])
    assert got.exit_code == 0
    assert json.loads(got.stdout) == "all"


@pytest.mark.parametrize("args", [["unset", "root"], ["set", "root", "new-root"]])
def test_config_root_validates_both_files_before_writing(
    cli, config_file: Path, args: list[str]
) -> None:
    """用户配置存在错误时，不得先脏写项目配置再报错。"""
    project = Path.cwd() / "config.yaml"
    project.write_text("root: ./old\n", encoding="utf-8")
    config_file.write_text("include: {}\nroot: ~/home\n", encoding="utf-8")
    before = (project.read_bytes(), config_file.read_bytes())

    result = cli(["--json", "config", *args])

    assert result.exit_code == 4
    assert result.stdout == ""
    assert "include" in result.stderr
    assert (project.read_bytes(), config_file.read_bytes()) == before


def test_config_unset_missing_key_exits_six(cli) -> None:
    """删除不存在的键 → NotFoundError，退出码 6（不是 4）。"""
    assert cli(["config", "init"]).exit_code == 0
    result = cli(["config", "unset", "no_such_key"])
    assert result.exit_code == 6
    assert "Traceback" not in result.stderr


def test_config_get_missing_key_exits_six(cli) -> None:
    assert cli(["config", "init"]).exit_code == 0
    result = cli(["config", "get", "no_such_key"])
    assert result.exit_code == 6


def test_config_show_without_file_exits_four(cli) -> None:
    """配置文件不存在 → ConfigError，退出码 4，并给出修复提示。"""
    result = cli(["config", "show"])
    assert result.exit_code == 4
    assert "config init" in result.stderr


def test_config_set_rejects_mapping_value(cli) -> None:
    """``set`` 不接受映射字面量，应引导用点号写法（退出码 4）。"""
    assert cli(["config", "init"]).exit_code == 0
    result = cli(["config", "set", "course_dirs", "{a: b}"])
    assert result.exit_code == 4
    assert "点号" in result.stderr


def test_config_show_json_is_valid_object(cli) -> None:
    assert cli(["config", "init"]).exit_code == 0
    result = cli(["--json", "config", "show"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["root"] == "~/courses"
    assert payload["max_depth"] == 3


def test_config_show_human_output_is_raw_yaml(cli) -> None:
    assert cli(["config", "init"]).exit_code == 0
    result = cli(["config", "show"])
    assert result.exit_code == 0
    assert "root:" in result.stdout


# ---------------------------------------------------------------- doctor / auth


def test_doctor_list_is_offline(cli) -> None:
    """``doctor --list`` 不碰网络，名字走 stdout。"""
    result = cli(["doctor", "--list"])
    assert result.exit_code == 0
    for name in ("python", "git", "browser", "network", "browser_backend"):
        assert name in result.stdout
    # Node / npm 是旧 Steel 后端的依赖，已经不需要了
    assert "node" not in result.stdout
    assert "npm" not in result.stdout


def test_doctor_list_json(cli) -> None:
    result = cli(["--json", "doctor", "--list"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert "python" in payload["checks"]


def test_auth_status_json_when_unconfigured(cli) -> None:
    """未配置凭据时 ``auth status --json`` 仍是合法 JSON，不报错。"""
    result = cli(["--json", "auth", "status"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["configured"] is False


def test_auth_logout_when_empty(cli) -> None:
    """无凭据时 logout 不报错，返回 removed=False。"""
    result = cli(["--json", "auth", "logout"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["removed"] is False


# ---------------------------------------------------------------- 配置分层与错误码


def test_bad_config_file_value_exits_four(cli, config_file: Path) -> None:
    """配置项校验失败（max_depth 越界）：`--json` 会校验，退出码 4。

    注意（实测行为）：``config show`` 的**人读模式**只回显原文、不做校验，
    所以人读模式下退出码仍是 0；校验发生在需要把配置实例化的 ``--json`` 路径。
    """
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text("max_depth: 999\n", encoding="utf-8")
    result = cli(["--json", "config", "show"])
    assert result.exit_code == 4
    assert "max_depth" in result.stderr

    # 人读模式不校验，只回显
    human = cli(["config", "show"])
    assert human.exit_code == 0
    assert "max_depth: 999" in human.stdout


def test_broken_yaml_exits_four(cli, config_file: Path) -> None:
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text("root: [unclosed\n", encoding="utf-8")
    result = cli(["--json", "config", "show"])
    assert result.exit_code == 4
    assert "Traceback" not in result.stderr


def test_explicit_missing_config_exits_four(cli, tmp_path: Path) -> None:
    """``--config`` 指向不存在的文件 → 明确报错，退出码 4。"""
    missing = tmp_path / "nope.yaml"
    result = cli(["--config", str(missing), "config", "show"])
    assert result.exit_code == 4


def test_env_override_wins_over_file(cli, monkeypatch) -> None:
    """环境变量层 > 配置文件层。"""
    assert cli(["config", "init"]).exit_code == 0
    monkeypatch.setenv("BB_SYNC_ROOT", "E:/from-env")
    result = cli(["--json", "config", "get", "root"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == "E:/from-env"


def test_env_override_reaches_settings(cli, monkeypatch) -> None:
    """``BB_SYNC_*`` 环境变量层 > 配置文件层。"""
    monkeypatch.setenv("BB_SYNC_MAX_DEPTH", "5")
    result = cli(["--json", "config", "init"])
    assert result.exit_code == 0
    got = cli(["--json", "config", "get", "max_depth"])
    assert got.exit_code == 0
    assert json.loads(got.stdout) == 5


# ---------------------------------------------------------------- 退出码语义


def test_exit_code_mapping_is_consistent() -> None:
    """退出码语义表必须与文档一致（docs/scripting.md）。"""
    from bb_sync.core.errors import (
        AuthError,
        ConfigError,
        EnvironmentError_,
        ExitCode,
        NetworkError,
        NotFoundError,
        UsageError,
    )

    assert int(ExitCode.SUCCESS) == 0
    assert UsageError("x").exit_code == 2
    assert AuthError("x").exit_code == 3
    assert ConfigError("x").exit_code == 4
    assert NetworkError("x").exit_code == 5
    assert NotFoundError("x").exit_code == 6
    assert EnvironmentError_("x").exit_code == 7
    assert int(ExitCode.INTERRUPTED) == 8


def test_json_mode_stdout_is_pure_json(cli) -> None:
    """``--json`` 时 stdout 必须能被 json.loads 一次解析（不被诊断信息污染）。"""
    assert cli(["config", "init"]).exit_code == 0
    result = cli(["--json", "config", "show"])
    assert result.exit_code == 0
    json.loads(result.stdout)  # 不允许抛异常
    # 诊断（若有）只在 stderr
    assert "root" not in result.stderr


def test_main_maps_target_closed_error_to_exit_7(monkeypatch, capsys) -> None:
    """顶层把 Playwright 断线映射为 EnvironmentError_（退出码 7），不打印堆栈。"""
    from bb_sync import cli as cli_mod
    from bb_sync.core import service

    cls = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )

    def _boom(_options):
        raise cls("Target page, context or browser has been closed")

    monkeypatch.setattr(service, "run_sync", _boom)
    monkeypatch.setattr(sys, "argv", ["bb-sync", "run"])
    with pytest.raises(SystemExit) as excinfo:
        cli_mod.main()

    assert excinfo.value.code == 7
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "浏览器在命令执行途中被关闭" in captured.err
    assert "不要手动关闭" in captured.err
    assert "未预期的错误" not in captured.err
    assert "Traceback" not in captured.err
    assert "提 issue" not in captured.err


def test_help_and_version_do_not_import_heavy_modules(tmp_path: Path) -> None:
    """新进程验证 --help / --version 不导入 playwright / pydantic / rich / keyring。"""
    import os
    import subprocess

    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import contextlib, io, sys\n"
        "from bb_sync.cli import main\n"
        "for arg in ('--help', '--version'):\n"
        "    sys.argv = ['bb-sync', arg]\n"
        "    buf = io.StringIO()\n"
        "    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):\n"
        "        try:\n"
        "            main()\n"
        "        except SystemExit as exc:\n"
        "            if exc.code not in (0, None):\n"
        "                raise\n"
        "bad = sorted(\n"
        "    {m.split('.')[0] for m in sys.modules}\n"
        "    & {'playwright', 'pydantic', 'rich', 'keyring'}\n"
        ")\n"
        "print(','.join(bad))\n"
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src) + (os.pathsep + existing if existing else "")
    env["BB_SYNC_HOME"] = str(tmp_path / ".bb-sync")
    env["BB_SYNC_NO_UPDATE_CHECK"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
