# bb-sync 测试与质量门禁

本文说明离线测试分层、隔离夹具、提交前检查、CI 流水线以及真实站点手工验证流程，锚定源码位于 `tests/`、`.github/workflows/ci.yml` 与 `scripts/debug_*.py`。

## 离线测试边界与隔离夹具

自动化测试套件完全离线运行：不发起网络请求、不读取或写入真实系统钥匙串、不拉起真实浏览器进程。只有真实站点手工验证才使用本机 Chrome / Edge 与真实凭据。

`tests/conftest.py` 提供 6 个公共夹具，其中 `isolated_env` 与 `fake_keyring` 为 `autouse=True`，覆盖全部用例：

| 夹具 | 启用方式 | 作用 |
| --- | --- | --- |
| `isolated_env` | 自动启用 | 将 `paths.BB_SYNC_HOME` 与 CWD 重定向到 `tmp_path`，清除环境变量中的 `BB_SYNC_*`，设置 `BB_SYNC_NO_UPDATE_CHECK=1`，并将 `launcher.PROFILE_ROOT`、`STATE_FILE`、`BROWSER_LOG` 指向临时目录 |
| `fake_keyring` | 自动启用 | 将 `keyring.get_password` / `set_password` / `delete_password` / `get_keyring` 替换为内存字典，阻止访问真实系统钥匙串 |
| `isolated_home` | 显式声明 | `isolated_env` 的语义别名，返回隔离根目录路径 |
| `config_file` | 显式声明 | 返回隔离后的配置文件路径（`$BB_SYNC_HOME/config.yaml`） |
| `cli` | 显式声明 | 在进程内调用 CLI，并复刻 `cli.main()` 的异常处理与 stderr 渲染，返回含 `exit_code`、`stdout`、`stderr`、`json()` 的 `CliResult` |
| `runner` | 显式声明 | 原生 Click `CliRunner` 实例，用于检查原始 `Result.output` 等底层字段 |

## 测试文件分层

`tests/` 按职责划分为多个测试模块。新增行为时按归属放入对应文件，确保纯逻辑与命令行契约均有覆盖：

| 文件 | 覆盖范围 |
| --- | --- |
| `tests/test_units.py` | 纯逻辑单元测试：配置分层与行级编辑、文件名与分类推断、下载版本核验与冲突保护、公告与待办解析及 `due.md` 合并、浏览器租约锁与断线识别、异常与退出码映射 |
| `tests/test_cli_e2e.py` | 进程内端到端 CLI 契约：退出码、stdout / stderr 分流、`--json` 纯净度、配置读写、入口冷启动防线与帮助样式 |
| `tests/test_sis.py` | SIS 纯解析与 CLI 契约：课程代码与学期 / career 解析、教学班与购物车模型、拒收提示及 `--json` 结构 |
| `tests/test_sis_outline.py` | SIS Course Outline 纯解析、嵌套表格课号匹配、多 offering 回退、防串课校验、断线传播与 `sis outline` CLI 契约 |
| `tests/test_skill.py` | agent skill 管理：随包源发现、`install` / `update` / `status` 状态机、内容哈希防覆盖与首次运行自动同步 |
| `tests/test_status.py` | My Grades 与提交回执的纯解析、`status` 默认过滤与 `--all` 行为及 `--json` 输出 |
| `tests/test_grades.py` | My Grades 成绩与总评的纯解析、多种页面变体、`grades` CLI 契约、`--write` 落盘与默认不落盘、登录失效 / 断线退出码及 `grades --help` 冷启动 |
| `tests/test_weights.py` | 配置 `weights` 校验与行级编辑边界、类别归因与加权估算、旧学期遗留行规则、Total 一致性核对（不一致 / 一致 / Total 为 `-` / 容差 / 旧学期行不误触发）及文本与 `--json` 契约 |
| `tests/test_submit.py` | 作业页 URL 解析、预览模式与 `--yes` / `--resubmit` 提交流程及错误分支 |
| `tests/test_update.py` | 更新检查纯逻辑：24 小时缓存、后台异步刷新与原子写缓存、安装方式检测与升级命令映射、网络异常静默、冷启动重依赖隔离 |
| `tests/test_update_e2e.py` | 自动更新提示 CLI 端到端：缓存命中零请求、慢网络不阻塞退出、TTY / `--json` / `--quiet` / CI / 禁用环境变量静默、失败命令不追加提示与 stderr 通道隔离 |

## 提交前质量门禁

所有涉及源码或测试的改动在提交前必须通过以下四项检查（纯文档改动至少人工核对命令示例与链接）：

Windows PowerShell：

```powershell
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

macOS zsh / bash：

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

开发过程中按关键字运行局部测试：

```shell
uv run pytest tests/test_units.py -k <关键字>
```

## CI 流水线

`.github/workflows/ci.yml` 在 `push` 到 `main` 与所有 `pull_request` 上运行三个任务：

| 任务 ID | 显示名称 | 运行环境 | 验证内容 |
| --- | --- | --- | --- |
| `quality-matrix` | `quality (<os>)` | `ubuntu-latest`、`macos-latest`、`windows-latest` | `uv sync`、`ruff check .`、`ruff format --check .`、`pyright`、`pytest -q` |
| `install-smoke` | `install smoke (clean container)` | `python:3.12-slim` 容器 | 从仓库或当前检出用 `uv tool install` 安装 wheel，校验 `--version`、`doctor --skip-network`、无参数退出码 0、随包 `skill install`、未知命令退出码 2 与 `--json` stdout 纯净度 |
| `quality` | `quality` | `ubuntu-latest` | 依赖 `quality-matrix` 全部通过，作为 `main` 分支保护要求的聚合门禁 |

CI 不启动浏览器，也不访问真实 Blackboard、SIS 或 OCTE 站点。

## 真实站点手工验证

登录流程、页面抓取、附件下载、作业提交与评教接口无法完全离线验证。修改这些路径时，在提交信息或 PR 说明中记录可重复的手工验证步骤（目标课程、完整命令与期望输出）。

推荐使用只读或预览命令验证真实站点：

- Blackboard 同步与待办：`bb-sync run --course <课程代码> --dry-run` 或 `bb-sync --json due --course <课程代码>`，核对课程列表、文件分类与待办条目。
- Blackboard 提交状态：`bb-sync --json status --course <课程代码>`，核对已提交作业的回执时间与文件名。
- Blackboard 成绩与总评：`bb-sync --json grades --course <课程代码>`，核对评分项、Total / Weighted Total 与页面显示；需要本地留档时先备份课程目录再试 `bb-sync grades --course <课程代码> --write`。
- SIS 课程查询与大纲：`bb-sync --json sis course MDS5111 --term 2026-27-2`（确认 `courses[0].code` 为 `MDS5111` 且包含 `sections`）与 `bb-sync --json sis outline DDA5001 MDS5111`（确认 `has_outline` 为 `true` 且返回 `assessment` 列表）。避免用真实账号执行无意图的选课或退课操作。
- OCTE 评教预览：`bb-sync --json cte --dry-run`，确认仅预览而不提交。

`scripts/debug_login.py`、`scripts/debug_courses.py` 与 `scripts/debug_course.py` 用于连接真实站点排查页面结构，不得纳入测试或 CI。

## 编写测试的常见陷阱

- 冷启动回归测试（`test_root_help_lists_subcommands_without_importing_them` 与 `test_help_does_not_import_rich`）会从 `sys.modules` 清除 `bb_sync.commands.*` 与 `rich` 后执行 `--help`；新增帮助渲染或顶层导入逻辑时，避免在根帮助路径触发这些模块导入。
- `bb-sync doctor` 的人类可读诊断全部写向 stderr，stdout 仅在 `--json` 时输出 JSON；断言体检输出时需检查对应流。
- GitHub Actions 的 shell 步骤默认启用 `set -e`，在工作流脚本里断言非零退出码时用 `|| rc=$?` 或 `|| true` 捕获状态码。
- 测试 `browser` 子命令或会话协调逻辑时，通过 monkeypatch 模拟 `launcher` 状态或临时锁文件，不要启动真实 Chrome / Edge 进程。
