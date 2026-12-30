# bb-sync 测试与质量门禁

本文说明测试怎么分层、为什么默认全离线，以及提交前必须跑什么。
实现约定见 [architecture.md](architecture.md)，日常开发流程见 [CONTRIBUTING.md](../CONTRIBUTING.md)。

## 离线红线

默认测试套件**不登录、不下载、不起浏览器、不碰真实钥匙串**。
默认测试与质量检查完全离线。可选的[离线浏览器验收](#可选的离线浏览器验收)使用本机 Chrome 或 Edge，无需学校账号。
`doctor` 探测本地环境并默认检查 Blackboard 连通性，不执行学校登录。`--skip-network` 只跳过该连通性检查，离线运行时还应关闭版本检查。

`tests/conftest.py` 自动把这些边界隔离掉，新测试直接用既有 fixture，不要连接真实环境：

| fixture | 作用 |
| --- | --- |
| `isolated_env`（autouse） | `BB_SYNC_HOME` 与 CWD 都指向临时目录，杜绝读到仓库里的 `config.yaml` |
| `fake_keyring`（autouse） | 换成内存假后端，凭据读写不落真钥匙串 |
| `isolated_home` | 单独拿隔离后的 `BB_SYNC_HOME` 路径 |
| `config_file` | 预置一份隔离的 `config.yaml` 路径 |
| `cli` | 进程内驱动完整 CLI，返回已归一化的退出码 / stdout / stderr |
| `runner` | Click 原生 `CliRunner`，需要看 `output` 等原始字段时用 |

## 测试分层

测试按职责划分。以下路径均相对于 `tests/`。共享的浏览器模拟和待办构造函数分别放在
`browser_helpers.py` 与 `due_protection_helpers.py`，避免测试文件相互导入。

| 核对重点 | 测试文件 |
| --- | --- |
| 配置分层、列表与嵌套映射编辑、凭据、环境检查 | `test_config.py`、`test_config_store.py`、`test_credentials.py`、`test_doctor.py` |
| 浏览器生命周期、租约、登录 | `test_browser_launcher.py`、`test_browser_leases.py`、`test_login.py` |
| 目录、分类、To Do 与公告 | `test_scraper_parsing.py`、`test_todos.py`、`test_announcements.py`、`test_announcement_parsing.py` |
| 下载索引、落盘和同步 | `test_download_index.py`、`test_downloader.py`、`test_sync.py` |
| 输出、退出码、断线与命令契约 | `test_output.py`、`test_errors.py`、`test_service_disconnect.py`、`test_service_errors.py`、`test_cli_e2e.py` |
| 提交、状态查询、SIS、OCTE | `test_submit.py`、`test_status.py`、`test_sis.py`、`test_sis_client.py`、`test_octe.py` |
| 技能安装与更新提示 | `test_skill.py`、`test_update.py`、`test_update_e2e.py` |

`test_service_errors.py` 经真实的 `cli.main` 验证内部错误、认证失败、网络故障和断线。测试中的站点和文件响应均由模拟对象提供。冷启动测试会清掉命令模块缓存，替换命令入口时务必在用例中取当前模块。

`tests/test_sis_client.py` 用模拟时钟和可替换的帧检查旧课程、延迟加载、永久超时与购物车单次写入。
`tests/test_octe.py` 用模拟客户端检查评教预览、筛课、多教师、背景字段提示和部分失败后的输出。

五个 Blackboard 命令共用登录会话。`test_service_disconnect.py` 验证登录失败时的参数传递、退出码及标签页、Playwright、浏览器会话的释放顺序。测试替换实际调用的模块属性。例如，使用 `scan_notices.load_announcements` 同时覆盖首读和复查，使用 `content_tasks.parse_content_tasks` 模拟正文解析故障。

### 待办同步

按下表选择 `tests/` 下的测试文件。`conftest.py` 提供模拟课程（`courses`）、带勾选与笔记的旧清单（`previous`）、原生作业及评分列（`native_deadlines`）和固定扫描日（`fixed_scan_day`）。

| 文件 | 核对重点 |
| --- | --- |
| `test_task_merge.py`、`test_task_markdown.py`、`test_task_write.py` | 任务合并、Markdown 渲染与写入 |
| `test_due_scope.py`、`test_due_checkboxes.py` | 扫描范围、预览与失败写入、勾选归属、手写笔记保留 |
| `test_due_missing_content.py`、`test_due_missing_todos.py`、`test_due_delivery.py` | 写前复核、目录缺项、未勾选任务、交付步骤与时间丢失 |
| `test_due_grades.py`、`test_due_recheck.py`、`test_due_announcement_changes.py` | 评分日期、跨课程复查、公告改期 |
| `test_due_mixed_sources.py`、`test_due_projects.py` | 多来源冲突、项目阶段、交付物迁移与连续同步 |
| `test_content_scan.py` | 课程发现、目录深度、附件、共用主页、分批加载与局部重试 |
| `test_content_tasks.py` | 正文、VeriGuide 与公告里的作业、交付步骤、免交范围和资料误判 |
| `test_deadline_time.py` | 截止日期与时刻、跨年区间、真实延期与否定表达、多来源冲突 |
| `test_announcement_events.py` | 公告归属、测验和考试场次、旧通知撤回、改期与取消对象、只依赖公告的命令行输出 |
| `test_columns_and_deadlines.py` | 评分列分页与归属、My Grades 截止栏、详情回读与加速条件 |

## 配置读写回归

在 PowerShell 和 zsh / bash 中运行 `uv run pytest tests/test_config.py tests/test_config_store.py tests/test_cli_e2e.py -k config`。重点检查 `include` 的列表与旧空映射、`keywords` 的默认值恢复、`course_dirs` 的兄弟项、注释和未知键保留，以及非法修改不会在校验失败时写入项目或用户配置。

## 可选的离线浏览器验收

本机已装 Chrome 或 Edge 时，可在仓库根目录显式运行以下命令。默认测试及 CI 均不收集这个文件。

```shell
uv run --no-sync pytest tests/offline_due_pages.py -v
```

`tests/fixtures/due_async.html` 模拟无计数折叠组、按需加载、悬停后立即或延迟改变按钮用途、遮罩、延迟分组与假空列表。测试使用一次性浏览器配置、离线上下文和内存路由，未登记的请求会被阻断并判为失败。无需账号，也不使用日常目录。它跨刷新记录点击次数，检查 `due` 和 `run` 首扫及复扫的预览、文件内容与修改时间，另测课程链接参数顺序、课程模块内嵌的加载提示、隐藏加载模板、同日多项公告缩减及空目录晚到的正文与附件。共用主页的用例检验正常路径只导航一次，在等待或重试菜单时能发现晚到的任务、丢失的行和时刻变化，并核对折叠组的点击次数。另测同课首页直达目录时保留正文预览、阻止不完整清单写入。耗时只作诊断，不用绝对秒数判定通过。

## 可选的线上只读核对

在获得授权后，用 `bb-sync --json due --root "~/bb-sync-private-check"`（请换成新的私人目录）与真实页面比对。核对各课的 `due_coverage`，检查同正文、不同课程的入口各出现一次，分开核对日期区间与交付步骤。检查评分列替代数与实际详情页数，并分别记录登录和数据读取耗时。对照 My Grades 的 Due 和详情里的 Due Date，记录冲突并检查是否误用了 Last Activity。若 `due_complete` 为假，应保留原清单并查看预览。请勿把真实课程内容或结果文件加入测试仓库。

## 提交前门禁（改动必须全绿）

```shell
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

涉及 CLI 契约、配置或输出通道的改动必须跑完整四件套；纯文档改动至少自查命令示例。
例如，单独验证提交超时可运行 `uv run pytest tests/test_submit.py -k submit_unknown_result`。

## CI

`.github/workflows/ci.yml` 在 push 与 PR 时运行：

- `quality`（ubuntu-latest、macos-latest、windows-latest 三平台矩阵）：Ruff lint、
  Ruff format check、Pyright、pytest；
- `install smoke`：干净容器里装 wheel 并冒烟，验证打包与入口可用。

启动浏览器、登录 Blackboard 和真实下载不在 CI 范围内。

## 真实站点逻辑怎么验

登录、抓取、下载这类逻辑无法离线覆盖，改动时在提交信息或 PR 里写清**可重复的手工验证步骤**
（用哪门课、敲什么命令、期望看到什么）。`scripts/debug_*.py` 是为此准备的手工脚本，
会真实登录并访问站点，不要放进测试、也不要在 CI 里跑。

SIS 查询的真实站点验证使用只读命令，例如
`bb-sync --json sis course MDS5111 --term 2026-27-2`，期望退出码为 0，JSON 中
`courses[0].code` 为 `MDS5111` 且包含至少一个 `sections` 项；不要用真实命令执行选课或退课。

### 验证待办保护

用 `uv run pytest -k "test_due_" -v` 运行待办保护测试及名称匹配的其他用例。只核对写入与范围时，可运行 `uv run pytest tests/test_due_scope.py tests/test_due_missing_content.py -v`。如需在 Blackboard 试用，请新建一个专用输出目录，避免改动日常清单。以下命令在 PowerShell 和 zsh / bash 中通用，请将课程代码替换成实际选修的课程。

1. 用 `bb-sync --json due --root ./due-trial` 扫描至少两门课。完整扫描后应看到 `written`。如果出现 `skipped_incomplete`，先核对提示中缺失的课程或来源，此时不会生成清单。
2. 在测试清单中勾选一项，并在 `<!-- bb-sync:end -->` 后加一行笔记。运行 `bb-sync --json due --course CSC5010 --root ./due-trial`。单课扫描正常时应返回 `skipped_scope`，原文件和修改时间保持不变。
3. 恢复第一步的范围再扫描。确认仍存在的同一任务保留勾选，手写笔记保留。还可以运行 `bb-sync --json run --dry-run --root ./due-trial`，确认预览不会改写文件。

## 测试相关常见坑

- 冷启动回归用例（`test_root_help_lists_subcommands_without_importing_them`、
  `test_help_does_not_import_rich`）会先清掉 `bb_sync.commands.*` / `rich` 再断言 `--help`
  没有把它们导回来；新增 help 逻辑时不要触发真实导入。
- `bb-sync doctor` 的诊断走 stderr。`bb-sync --json doctor` 会在必查项失败时先输出体检报告再退出 7，`bb-sync doctor --list` 会把检查项列表写到 stdout。
- GitHub Actions 的 run 默认 `set -e`，断言非零退出码需用 `|| true` 兜住（见 `ci.yml` 注释）。
- 不要在默认测试里真的拉起浏览器进程；`browser` 子命令的用例都用 monkeypatch 假造实例状态。
