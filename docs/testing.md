# bb-sync 测试与质量门禁

本文说明离线测试分层、隔离夹具、提交前检查、CI 流水线以及真实站点手工验证流程，锚定源码位于 `tests/`、`.github/workflows/ci.yml` 与 `scripts/debug_*.py`。

## 离线测试边界与隔离夹具

默认 pytest 与 CI 完全离线，不发起网络请求、不读写系统钥匙串、不启动浏览器。可选的离线浏览器测试只访问模拟页面。真实凭据仅用于经授权的站点验证。

`tests/conftest.py` 中的 `isolated_env` 与 `fake_keyring` 自动覆盖全部用例。下表列出常用夹具。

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
| `tests/test_core.py`、`tests/test_config.py`、`tests/test_config_cli_fixes.py` | 异常与退出码、配置分层、行级编辑与 CLI 边界 |
| `tests/test_browser.py`、`tests/test_browser_infra.py` | 浏览器租约锁、断线识别与会话管理 |
| `tests/test_scraper.py`、`tests/test_blackboard_refactor.py` | 课程抓取、公告解析与站点模块兼容性 |
| `tests/test_downloader.py` | 下载通道、完整响应与版本核验、旧缓存、断线和进度 |
| `tests/test_download_recovery.py`、`tests/test_download_paths.py` | 传输中保存批注、并行写入、共享文件恢复、实际路径与根文件保护 |
| `tests/test_due.py` | 待办解析与 `due.md` 合并 |
| `tests/test_course_dirs.py` | 跨学期目录归属、同课改名、旧文件保留、写入冲突隔离以及清单勾选和笔记保护 |
| `tests/test_retire.py`、`tests/test_activity.py` | 按 ID 或目录退役、公告归属、交付区间与要求变更、附件失败和活跃度基线 |
| `tests/test_sis_refactor.py`、`tests/test_octe.py` | SIS 服务与购物车、OCTE 评教 |
| `tests/test_cli_e2e.py` | 进程内端到端 CLI 契约：退出码、stdout / stderr 分流、`--json` 纯净度、配置读写、入口冷启动防线与帮助样式 |
| `tests/test_sis.py` | SIS 纯解析与 CLI 契约：课程代码与学期 / career 解析、教学班与购物车模型、拒收提示及 `--json` 结构 |
| `tests/test_skill.py` | agent skill 管理：随包源发现、`install` / `update` / `status` 状态机、内容哈希防覆盖与首次运行自动同步 |
| `tests/test_status.py` | My Grades 与提交回执的纯解析、`status` 默认过滤与 `--all` 行为及 `--json` 输出 |
| `tests/test_grades.py` | My Grades 成绩与总评的纯解析、多种页面变体、`grades` CLI 契约、`--write` 落盘与默认不落盘、成绩快照缺项与跨课跳转、登录失效 / 断线退出码及 `grades --help` 冷启动 |
| `tests/test_weights.py` | 配置 `weights` 校验与行级编辑边界、类别归因与加权估算、旧学期遗留行规则、Total 一致性核对（不一致 / 一致 / Total 为 `-` / 容差 / 旧学期行不误触发）及文本与 `--json` 契约 |
| `tests/test_submit.py` | 作业页 URL 解析、预览模式与 `--yes` / `--resubmit` 提交流程及错误分支 |
| `tests/test_update.py` | 更新检查纯逻辑：24 小时缓存、后台异步刷新与原子写缓存、安装方式检测与升级命令映射、网络异常静默、冷启动重依赖隔离 |
| `tests/test_update_e2e.py` | 自动更新提示 CLI 端到端：缓存命中零请求、慢网络不阻塞退出、TTY / `--json` / `--quiet` / CI / 禁用环境变量静默、失败命令不追加提示与 stderr 通道隔离 |

### 待办同步

按下表选择 `tests/` 下的测试文件。`conftest.py` 提供模拟课程（`courses`）、带勾选与笔记的旧清单（`previous`）、原生作业及评分列（`native_deadlines`）和固定扫描日（`fixed_scan_day`）。

| 文件 | 核对重点 |
| --- | --- |
| `test_due_protection.py` | `due` 与 `run` 的扫描范围、缺项复查、多来源冲突与迁移、勾选与手写笔记保留 |
| `test_content_scan.py` | 课程发现、目录深度、附件、共用主页、分批加载与局部重试 |
| `test_content_tasks.py` | 正文、VeriGuide 与公告里的作业、交付步骤、免交范围和资料误判 |
| `test_deadline_time.py` | 截止日期与时刻、跨年区间、真实延期与否定表达、多来源冲突 |
| `test_announcement_events.py` | 公告归属、测验和考试场次、旧通知撤回、改期与取消对象、只依赖公告的命令行输出 |
| `test_columns_and_deadlines.py` | 评分列分页与归属、My Grades 截止栏、旧学期行与同名候选、详情回读与加速条件 |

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
uv run pytest tests/test_due_protection.py -k subset
```

## CI 流水线

`.github/workflows/ci.yml` 在 `push` 到 `main` 与所有 `pull_request` 上运行三个任务：

| 任务 ID | 显示名称 | 运行环境 | 验证内容 |
| --- | --- | --- | --- |
| `quality-matrix` | `quality (<os>)` | `ubuntu-latest`、`macos-latest`、`windows-latest` | `uv sync`、`ruff check .`、`ruff format --check .`、`pyright`、`pytest -q` |
| `install-smoke` | `install smoke (clean container)` | `python:3.12-slim` 容器 | 从仓库或当前检出用 `uv tool install` 安装 wheel，校验 `--version`、`doctor --skip-network`、无参数退出码 0、随包 `skill install`、未知命令退出码 2 与 `--json` stdout 纯净度 |
| `quality` | `quality` | `ubuntu-latest` | 依赖 `quality-matrix` 全部通过，作为 `main` 分支保护要求的聚合门禁 |

CI 不启动浏览器，也不访问真实 Blackboard、SIS 或 OCTE 站点。

## 可选的离线浏览器验收

本机已装 Chrome 或 Edge 且项目依赖已就绪时，可在仓库根目录显式运行以下命令。默认 pytest 和 CI 不收集这个文件。

```shell
uv run --no-sync pytest tests/offline_due_pages.py -v
```

`tests/fixtures/due_async.html` 使用一次性浏览器配置、离线上下文和内存路由，未登记的请求会被阻断并判为失败。无需账号，也不使用日常目录。

- 对照 `due` 和 `run` 首扫与复扫的预览、文件内容和修改时间。检查假空列表、延迟分组、同日多项公告缩减、目录晚到的正文与附件。
- 检查共用主页只导航一次，重试时能发现缺行和时刻变化。核对每组点击次数，确保无计数、遮挡、悬停后立即或延迟改变用途的控件不会被误点。
- 检查课程首页直达目录时保留正文预览，阻止不完整清单写入。耗时仅用于诊断。

## 真实站点手工验证

登录流程、页面抓取、附件下载、作业提交与评教接口无法完全离线验证。修改这些路径时，在提交信息或 PR 说明中记录可重复的手工验证步骤（目标课程、完整命令与期望输出）。

推荐使用只读或预览命令验证真实站点：

- Blackboard 同步与待办：`bb-sync run --course <课程代码> --dry-run` 或 `bb-sync --json due --course <课程代码> --root ./due-trial`，核对课程列表、文件分类与待办条目。
- Blackboard 提交状态：`bb-sync --json status --course <课程代码>`，核对已提交作业的回执时间与文件名。
- Blackboard 成绩与总评：`bb-sync --json grades --course <课程代码>`，核对评分项、Total / Weighted Total 与页面显示；需要本地留档时先备份课程目录再试 `bb-sync grades --course <课程代码> --write`。
- SIS 课程查询：`bb-sync --json sis course MDS5111 --term 2026-27-2`，确认退出码为 0，且 `courses[0].code` 为 `MDS5111` 并包含至少一个 `sections` 项。避免用真实账号执行无意图的选课或退课操作。
- OCTE 评教预览：`bb-sync --json cte --dry-run`，确认仅预览而不提交。

`scripts/debug_login.py`、`scripts/debug_courses.py` 与 `scripts/debug_course.py` 用于连接真实站点排查页面结构，不得纳入测试或 CI。

### 验证待办保护

离线测试运行 `uv run pytest tests/test_due_protection.py -v`。如需在 Blackboard 试用，请新建一个专用输出目录，避免改动日常清单。以下命令在 PowerShell 和 zsh / bash 中通用，请将课程代码替换成实际选修的课程。

1. 用 `bb-sync --json due --root ./due-trial` 扫描至少两门课。完整扫描后应看到 `written`。如果出现 `skipped_incomplete`，先核对提示中缺失的课程或来源，此时不会生成清单。
2. 在测试清单中勾选一项，并在 `<!-- bb-sync:end -->` 后加一行笔记。运行 `bb-sync --json due --course CSC5010 --root ./due-trial`。单课扫描正常时应返回 `skipped_scope`，原文件和修改时间保持不变。
3. 恢复第一步的范围再扫描。确认仍存在的同一任务保留勾选，手写笔记保留。还可以运行 `bb-sync --json run --dry-run --root ./due-trial`，确认预览不会改写文件。

离线浏览器测试中的 My Grades 场景覆盖独立截止栏、第二项新增、旧清单、真实零分与未公布状态。表内仍显示加载提示、旁栏误报空态或只显示首行时，核对 `grades --write` 保留原件及修改时间，待办中 `grades_ok=false`。明确空表和带旁栏提示的完整成绩表都应正常读取。

### 验证课件和课程目录

先用临时输出目录预览两门课，确认 `course list` 中的 ID、退役状态及分配目录与单课筛选一致。获准进行真实下载后，对同一小附件连续同步两次，核对第一次返回的 `files[].path` 和两次的文件内容、修改时间。只在测试副本上模拟本地批注，确认下一次同步仍保留原件。不要用 `exists` 推断没有网络传输。

版本冲突、零字节异常、共享路径分流和首次并发写入使用离线数据复验。运行 `uv run pytest tests/test_download_recovery.py tests/test_download_paths.py tests/test_downloader.py tests/test_course_dirs.py`，确认预期非空却下载失败时 `run.failed` 增加，且该课不会出现在 `stale_courses`。

逐课对照 `due_coverage` 和页面原文。核对跨课同文入口、日期区间、交付步骤、My Grades 的 Due 与详情中的 Due Date，避免误用 Last Activity。记录评分列替代数、实际详情页数和登录、读取各阶段的耗时。请勿把真实课程内容或结果文件加入仓库。

## 编写测试的常见陷阱

- 冷启动回归测试（`test_root_help_lists_subcommands_without_importing_them` 与 `test_help_does_not_import_rich`）会从 `sys.modules` 清除 `bb_sync.commands.*` 与 `rich` 后执行 `--help`；新增帮助渲染或顶层导入逻辑时，避免在根帮助路径触发这些模块导入。
- `bb-sync doctor` 的人类可读诊断全部写向 stderr，stdout 仅在 `--json` 时输出 JSON；断言体检输出时需检查对应流。
- GitHub Actions 的 shell 步骤默认启用 `set -e`，在工作流脚本里断言非零退出码时用 `|| rc=$?` 或 `|| true` 捕获状态码。
- 测试 `browser` 子命令或会话协调逻辑时，通过 monkeypatch 模拟 `launcher` 状态或临时锁文件，不要启动真实 Chrome / Edge 进程。
