# bb-sync 架构与实现约定

本文定义 `bb-sync` 的模块边界与五项核心约束，锚定源码目录 `src/bb_sync/`、技能源 `skills/bb-sync/` 与离线测试目录 `tests/`。修改源码前先核对本文约束；红线速查见 [AGENTS.md](../AGENTS.md)，配置键参考见 [config.md](config.md)，输出契约见 [scripting.md](scripting.md)，测试与门禁见 [testing.md](testing.md)。

## 目录与模块职责

| 路径 | 职责 |
| --- | --- |
| `src/bb_sync/cli.py` | CLI 入口：组装全局选项、`LazyGroup` 延迟注册 13 个子命令组、统一异常捕获与退出码映射 |
| `src/bb_sync/context.py` | 全局运行时上下文（`--json` / `--quiet` / `--verbose` / `--config`），延迟加载配置与输出组件 |
| `src/bb_sync/paths.py` | 运行时根目录 `BB_SYNC_HOME`（默认 `~/.bb-sync`）与 `config.yaml` 查找顺序 |
| `src/bb_sync/creds.py` | 系统钥匙串（keyring）凭据读写与账号脱敏 |
| `src/bb_sync/commands/` | 13 个子命令模块，按命令拆分：`run`、`due`、`doctor`、`config`、`auth`、`course`、`sis`、`submit`、`status`、`grades`、`cte`、`skill`、`browser` |
| `src/bb_sync/core/` | 核心服务与基础组件：`config`（分层加载）、`config_store`（行级 YAML 编辑）、`service`（同步、待办与成绩编排）、`due`（`due.md` 合并与渲染）、`grades`（`grades.md` 渲染与原子写入）、`weights`（配置权重归因与加权估算）、`status`（提交状态解析）、`skill`（随包技能安装与哈希校验）、`doctor`（环境体检）、`output`（`Console` 与 16 色语义色板）、`errors`（异常体系与退出码）、`help`（帮助样式）、`update`（`gh` 风格非阻塞更新检查：24 小时缓存、后台刷新、安装方式检测与 stderr 升级提示） |
| `src/bb_sync/blackboard/` | Blackboard 站点交互：`login`（ADFS SSO）、`scraper`（课程、内容区、公告与待办抓取）、`downloader`（版本核验、冲突保护与流式下载）、`submitter`（作业上传与 Start New 追加提交）、`status`（My Grades 与提交回执查询）、`grades`（My Grades 成绩与总评只读抓取）、`grades_parsing`（成绩纯解析）、`models`（领域模型与序列化） |
| `src/bb_sync/sis/` | SIS 站点交互：`session`（VPN + ADFS 会话）、`search`（Class Search）、`outline`（Browse Catalog 官方 Course Outline）、`cart`（Shopping Cart 与选课窗口）、`client`（门面）、`service`（浏览器编排）、`parsing` / `outline_parsing`（纯解析）、`models`（课程、大纲与购物车模型） |
| `src/bb_sync/octe/` | OCTE 评教交互：`client`（复用 ADFS 登录态调用 `/admin-api/cte/**`）、`survey`（问卷答卷与提交负载构建） |
| `src/bb_sync/browser/launcher.py` | 本机 Chrome / Edge 探测、分离启动、CDP 接入、隔离 profile、多进程会话租约与控制锁 |
| `src/bb_sync/browser/errors.py` | 基于 MRO 类名与模块前缀识别 Playwright `TargetClosedError`，运行期不导入 Playwright |
| `skills/bb-sync/` | 随包分发的 agent skill 规范源；Hatch 构建 wheel 时通过 `pyproject.toml` 复制到 `bb_sync/skills/bb-sync` |
| `tests/` | 全离线测试套件，含 `conftest.py` 与按职责拆分的测试模块（完整清单见 [testing.md](testing.md)） |
| `scripts/debug_*.py` | 连接真实站点的手工调试脚本，不属于自动化测试套件 |
| `docs/` | 面向用户与贡献者的技术文档：`commands.md`、`config.md`、`scripting.md`、`architecture.md`、`testing.md` |

## 输出通道约定

源码位置：`src/bb_sync/core/output.py`。

所有命令通过 `core.output.Console` 输出，禁止直接调用 `print`。结果数据写向 stdout，日志、进度、警告与错误写向 stderr。

`Console` 默认关闭 Rich markup 解析，避免诊断文本中的 `[new]`、`[cte]`、`[assignments]` 等方括号片段被误解析为样式标签。需要强调诊断片段时，调用 `console.line((文本, 样式), ...)` 并只使用 `output.py` 定义的 `STYLE_*` 16 色语义常量，不在调用点硬编码颜色名或 256 色值。

非 TTY 环境、设置非空 `NO_COLOR` 或启用 `--json` 时，着色自动关闭。启用 `--json` 时，stdout 仅输出单个 JSON 文档；命令失败时 stdout 保持为空，错误信息与修复提示写向 stderr。新增命令或变更 JSON 字段时，同步更新 [scripting.md](scripting.md) 与对应测试。

## 异常与退出码约定

源码位置：`src/bb_sync/core/errors.py`、`src/bb_sync/cli.py`。

可预期错误统一抛出 `BbSyncError` 及其子类，由异常类自带的 `exit_code` 决定进程退出码，禁止在业务代码中调用裸 `sys.exit()` 或返回临时整数。面向用户的可预期错误需附带可操作的 `hint`，说明下一步应执行的命令或排查动作。

未捕获的意外异常由 `cli.py` 顶层捕获：向 stderr 打印完整堆栈与 issue 反馈链接，并以退出码 1 结束。完整退出码定义（0-8）与脚本分支示例见 [scripting.md](scripting.md)。

## 入口冷启动约定

源码位置：`src/bb_sync/cli.py`、`src/bb_sync/context.py`、`src/bb_sync/commands/__init__.py`。

`cli.py`、`context.py` 与 `commands/__init__.py` 顶层不得导入 `playwright`、`pydantic`、`rich` 或 `keyring`，保证 `bb-sync --version` 与 `bb-sync --help` 快速返回。

`cli.py` 通过 `LazyGroup` 实现两级延迟加载：渲染根帮助列表时仅用 `SUBCOMMANDS` 元信息构造占位命令，不导入任何子命令模块；实际执行某条子命令或查看其 `--help` 时，才导入对应的 `bb_sync.commands.<name>` 模块。回归防线位于 `tests/test_cli_e2e.py`，新增命令或帮助逻辑时需保持该测试通过。

## 更新检查与提示约定

源码位置：`src/bb_sync/core/update.py`、`src/bb_sync/cli.py`。

更新检查只做锦上添花的版本提醒，不能影响主命令的结果、退出码或冷启动：

- **零重依赖**：`update.py` 顶层只导入标准库与 `bb_sync.paths` / `__version__`，不得导入 `rich`、`playwright`、`pydantic` 或 `keyring`；
- **24 小时本地缓存 + 后台刷新**：结果（含网络失败）原子写入 `BB_SYNC_HOME/update-check.json`（临时文件 + `os.replace`）。缓存有效期内不发起任何网络请求；缓存缺失或过期时在命令分发阶段启动后台 daemon 线程，以短超时（`REQUEST_TIMEOUT_SECONDS`）异步查询 GitHub Releases 并写回缓存；主命令结束只读取已完成结果或上次缓存，最多等待 `MAX_NOTIFY_WAIT_SECONDS`（50ms），慢网络 / 断网时立即退出，结果留给下次运行；
- **严格静默**：仅在命令成功结束且 `stderr` 为交互式 TTY 时输出到 `stderr`；`--json` / `--quiet`、`--help` / `--version` / shell 补全、常见 CI 环境变量（`CI`、`GITHUB_ACTIONS`、`GITLAB_CI`、`CIRCLECI`、`BUILDKITE`、`JENKINS_URL` 等）或禁用开关（`BB_SYNC_NO_UPDATE_CHECK`、`BB_SYNC_NO_UPDATE_NOTIFIER`、`NO_UPDATE_NOTIFIER`）生效时完全静默且不发起检查；非零退出或被中断时不在错误后追加提示；
- **gh 风格提示**：仅 1–2 行，显示 `当前版本 → 最新版本`，并根据检测到的安装方式（`uv tool` / `pip` / `pipx` / 可编辑源码）给出一行可直接复制的升级命令与 Release 链接；所有网络 / DNS / SSL / 解析 / IO 异常静默吞掉，绝不改变退出码。

`cli.py` 通过根回调启动后台检查、通过 Click `result_callback` 在成功结束后读取结果，并保留 `update.py` 既有公开符号（`ReleaseInfo`、`UpdateInfo`、`is_outdated`、`fetch_latest_release`、`check_for_update`、`notify_if_outdated` 等）供兼容调用。

## 配置分层与行级编辑约定

源码位置：`src/bb_sync/core/config.py`、`src/bb_sync/core/config_store.py`、`src/bb_sync/paths.py`。

配置按四层优先级合并：CLI 参数 > `BB_SYNC_<KEY>` 环境变量 > 配置文件 > `Settings` 内置默认。配置文件查找顺序为 `--config` 指定路径 > 当前工作目录 `config.yaml` > `BB_SYNC_HOME/config.yaml`。

`bb-sync config set` 与 `bb-sync config unset` 通过 `core/config_store.py` 执行行级编辑，保留用户注释与未声明的未知键，禁止把整份 YAML 反序列化后重写。`paths.BB_SYNC_HOME` 在模块导入时按环境变量快照，测试通过 monkeypatch 覆盖模块属性实现隔离。完整配置项与环境变量说明见 [config.md](config.md)。

## 浏览器后端、下载安全与站点边界

`bb-sync` 只驱动用户本机已安装的 Chrome 或 Edge，不引入 Node、npm 或需要联网下载的额外浏览器运行时。

### 进程生命周期与多进程租约

源码位置：`src/bb_sync/browser/launcher.py`。

浏览器以独立分离进程拉起（Windows 使用 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`，POSIX 使用 `start_new_session`），传入 `--remote-debugging-port=0` 与 `--user-data-dir`，Playwright 仅作为 CDP 客户端接入。端口通过读取浏览器写入 profile 目录的 `DevToolsActivePort` 发现，不使用固定端口或自建端口表。

用户 profile 严格隔离在 `BB_SYNC_HOME/.browser-profile/<chrome|edge>`，任何情况下不读取或修改用户的日常浏览器 profile。关闭浏览器只通过 CDP `Browser.close`（`stop_browser`），不按 PID 强杀进程，避免误杀系统回收的 PID 或导致登录态未落盘。

多进程并发由 `BB_SYNC_HOME/.browser-profile/leases/` 目录协调。每次活跃会话持有两个分离文件：`<session_id>.lock` 写入单字节占位符并持有 OS 独占锁（POSIX `fcntl.flock` / Windows `msvcrt.locking`），`<session_id>.json` 保存 PID、浏览器类型、可执行路径、CDP 端口、显示模式与启动时间。锁文件与元数据文件分离的原因是 Windows 强制字节锁会阻止其他进程读取锁住的区域。

短时实例控制锁 `leases/control.lock` 将「清理失效租约、决定复用或重启实例、登记新租约」串行化。存在其他活跃租约且当前命令需要切换浏览器类型或有头/无头模式时，抛出 `EnvironmentError_`（退出码 7）拒绝打断对方。进程崩溃时操作系统内核自动释放文件锁，后续扫描将其识别为陈旧租约并清理。

默认模式下，命令结束时在 `browser_session` 的 `finally` 阶段注销租约；若无其他活跃租约，则关闭浏览器。传入 `--keep-open` 时，命令退出仍会注销自身租约，仅保留浏览器实例供后续同模式命令复用或异模式命令重启。显式执行 `bb-sync browser stop` 会直接经 CDP 关闭当前实例。

### 标签页隔离与断线传播

源码位置：`src/bb_sync/browser/launcher.py`、`src/bb_sync/browser/errors.py`。

`connect(p, session)` 作为上下文管理器使用，必须置于 `with sync_playwright() as p:` 块内。进入时通过 `ctx.new_page()` 为当前命令创建独立标签页，退出时仅关闭该命令自建的页面，保证 `page.close()` 在 Playwright 客户端退出前完成。

`browser/errors.py` 通过异常类 MRO 中的 `TargetClosedError` 类名与 Playwright 模块前缀识别浏览器意外断开，不触发 Playwright 导入。下载探测、下载通道、同步编排、待办扫描、状态采集、提交回执与登录流程的容错边界遇到断线异常时一律向上传播，由 `cli.py` 顶层统一转换为 `EnvironmentError_`（退出码 7）并给出中文修复提示。

### 下载版本核验与本地修改保护

源码位置：`src/bb_sync/blackboard/downloader.py`。

附件下载分两步执行：`probe` 通过 `HEAD` 获取文件名、体积与版本标识（扩展名缺失或不可信时通过 `Range` 补读文件头嗅探）；实际下载优先触发浏览器原生 `<a download>` 流式落盘，首次失败后在当前会话熔断并回退到 `request.get` 整块读取。所有落盘先写入临时 `.part` 文件，校验完成后再通过 `os.replace` 原子替换。

版本记录保存在 `BB_SYNC_HOME/downloads/<sha256>.json`，按课程根目录与附件 URL 隔离，保存本地路径、文件大小、SHA-256 摘要以及 `ETag` / `Last-Modified`。同步按以下规则决策：

| 本地文件状态 | 远端文件状态 | 处理行为 |
| --- | --- | --- |
| 未修改 | 未更新 | 跳过下载，仅发一次 `HEAD` |
| 未修改 | 已更新 | 完整下载并校验后原子替换原文件 |
| 已修改 | 未更新 | 保留本地修改，不覆盖 |
| 已修改 | 已更新 | 保留本地修改，远端版本按 URL 摘要另存并输出警告 |
| 无历史版本记录 | 内容一致 | 接管为已核验版本，写入版本记录 |
| 无历史版本记录 | 内容不同 | 保留原文件，远端版本按 URL 摘要另存并输出警告 |

不同 URL 指向同一目标文件名且内容不同时，后续条目落盘到按 URL 摘要命名的稳定副本路径并写入各自版本记录，后续同步各自复用路径。下载校验拒绝三类异常响应：长度与 `Content-Length` 不符的文件、覆盖非 HTML 附件（含 `.csv` 等文本文件）的 HTML 登录拦截页、以及 `Content-Range` 未覆盖完整文件的 `206 Partial Content` 响应。版本缓存优先采信 `GET` 响应头；浏览器通道缺少响应头时通过一次 `Range: bytes=0-0` 请求确认 `GET` 侧版本标识。

### 港中深站点操作边界

`bb-sync` 仅适配香港中文大学（深圳）的三个站点，不为其他站点引入通用化假设：

- Blackboard（`bb.cuhk.edu.cn`）：`run`、`due`、`course list`、`status`、`grades` 仅执行只读访问；`grades --write` 只写本地课程目录的 `grades.md`。`submit` 默认预览，必须显式传入 `--yes` 才上传并点击提交，已有提交记录时需显式传入 `--resubmit --yes` 才点击 `Start New` 追加新 attempt。
- SIS（`vpn.cuhk.edu.cn` + `sis.cuhk.edu.cn`）：`sis course`、`sis outline` 与 `sis cart` 仅执行只读查询；`sis add` 与 `sis remove` 仅修改 Enrollment Shopping Cart，不点击最终 Enroll，不影响已选上的课程。购物车与 Browse Catalog 表单均通过当前帧 URL 提交，避免使用 PeopleSoft 页面中过期的 VPN 重写 token。
- OCTE（`octe.cuhk.edu.cn`）：`cte` 复用隔离 profile 中的 ADFS 登录态，读取 `localStorage.ACCESS_TOKEN` 后通过同源 `page.request` 调用 `/admin-api/cte/**` 接口（绕开前端页面的反调试拦截）。提交后不可撤回，提交前支持 `--dry-run` 预览。

## 开发与运维约束

- Windows（PowerShell）与 macOS（zsh / bash）均为一级目标平台，路径解析、后台进程参数与浏览器探测改动需同时覆盖两类系统。
- 课程资料受版权保护，下载目录（默认 `~/courses`）与本地临时调试目录（如 `courses/`、`.workbuddy/`）禁止提交到仓库或外传。
- 需要强制终止残留的隔离浏览器实例时，运行 `bb-sync browser stop` 经 CDP 正常退出，避免直接按 PID 杀进程留下失效的 `DevToolsActivePort`。
