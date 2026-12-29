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
| `src/bb_sync/core/` | 核心服务与基础组件：`config`（分层加载）、`config_store`（行级 YAML 编辑）、`service`（同步、待办与成绩编排）、`course_dirs`（目录归属与写入检查）、`activity`（课程活跃度与退役过滤）、`due`（`due.md` 合并与渲染）、`grades`（`grades.md` 渲染与原子写入）、`weights`（配置权重归因与加权估算）、`status`（提交状态解析）、`skill`（随包技能安装与哈希校验）、`doctor`（环境体检）、`output`（`Console` 与 16 色语义色板）、`errors`（异常体系与退出码）、`help`（帮助样式）、`update`（`gh` 风格非阻塞更新检查：24 小时缓存、后台刷新、安装方式检测与 stderr 升级提示） |
| `src/bb_sync/blackboard/` | Blackboard 站点交互：`login`（ADFS SSO）、`scraper`（课程、内容区、公告与待办抓取）、`announcements`（公告解析、课程分发与 Markdown 渲染）、`downloader`（版本核验、冲突保护与流式下载）、`submitter`（作业上传与 Start New 追加提交）、`status` / `status_parsing`（My Grades 与提交回执查询和解析）、`gradebook`（My Grades 页面快照与课程校验）、`grades`（成绩与总评只读抓取）、`grades_parsing`（成绩纯解析）、`models`（领域模型与序列化） |
| `src/bb_sync/sis/` | SIS 站点交互：`client`（兼容入口）、`service`（查询与购物车编排）、`session`（VPN + ADFS 登录）、`search`（Class Search）、`cart`（Shopping Cart 操作）、`parsing`（页面解析与拒收提示）、`models`（查询与购物车模型） |
| `src/bb_sync/octe/` | OCTE 评教交互：`service`（评教编排）、`client`（复用 ADFS 登录态调用 `/admin-api/cte/**`）、`survey`（问卷答卷与提交负载构建） |
| `src/bb_sync/browser/` | `launcher`（本机 Chrome / Edge 探测、分离启动、CDP 接入、隔离 profile 和标签页）、`leases`（多进程租约与控制锁）、`adfs`（共用登录流程） |
| `src/bb_sync/browser/errors.py` | 基于 MRO 类名与模块前缀识别 Playwright `TargetClosedError`，运行期不导入 Playwright |
| `skills/bb-sync/` | 随包分发的 agent skill 规范源；Hatch 构建 wheel 时通过 `pyproject.toml` 复制到 `bb_sync/skills/bb-sync` |
| `tests/` | 全离线测试套件，含 `conftest.py` 与按职责拆分的测试模块（完整清单见 [testing.md](testing.md)） |
| `scripts/debug_*.py` | 连接真实站点的手工调试脚本，不属于自动化测试套件 |
| `docs/` | 面向用户与贡献者的技术文档：`commands.md`、`config.md`、`scripting.md`、`architecture.md`、`testing.md` |

## 待办扫描与写入保护

`core.service` 编排 `run` 和 `due` 的扫描。课程模块仍在加载时，仅凭侧栏链接无法确认范围。退役过滤和临时指定课程都可能缩小扫描范围。若遗漏旧清单中的课程，保留该文件。明确指定的课程在 Blackboard 上找不到时，也不能按空课处理。

列课和各扫描命令按完整课程列表分配目录和识别退役标识，再筛选目标课程。只读规划不创建文件。同一 `BB_SYNC_HOME` 下的进程在创建课程归属标记和写入成绩时，按最终目录取得同一把锁，在锁内复查课程 ID。网络访问不占用这把锁。不要让不同配置根目录的进程并发写入同一输出目录。活动记录分别保存日期与交付要求的摘要，复查新增附件时的下载失败同样会抑制本课退役提醒。

全局公告首读与复查共用完整课程目录，先匹配投递标题，再按唯一课程代码归属。即使只选一门课，其他课程仍参与归属判断。如果公告投递标题与已消失的退役课全名一致，或投递学期与唯一候选课程的学期明确冲突，程序不会按课号转交公告。复查只剩归属不明的公告时，保留相关课程的旧公告和原清单，不能按空组处理。只有本轮选中的课程才会进入待办和公告文件。

判断课程是否仍有未来任务时，检查单日截止、交付区间和各来源的候选日期。自动生成的成绩与公告文件不计入课件更新。

### 主页与目录

`service._HomeTodos` 按课程 ID 暂存本轮 To Do 结果。首次进入课程主页时，`content._read_menu` 同时记录已见目录。两者分别判断快照是否完整。菜单重新导航时也复核 To Do，延续原来的行数、时刻和点击记录。菜单导航失败时仍可单独读取 To Do。首页直达本课目录时，菜单在取样前后核对站点、课程和目录 ID，To Do 仍须在课程主页读取。复查 Content 正文只遍历目录，不重置 To Do 的重试预算。

`scraper.list_snapshot` 判断首屏加载时间与空提示可见性。目录显示空提示时，至少等首屏加载满 3 秒再确认连续快照。`retry.stable_view` 检查快照是否稳定，`ReadCoverage` 在局部重试间保留已见条目、未确认分组和尝试过的折叠组。公告按类型比较去重后的场次和作业数，避免同一天的多项中漏掉一项。

To Do 逐组核对行数，缺少计数的空组不能默认算作零项。仅在课程主页识别到已知时间分组、明确正计数和唯一受控空列表时才尝试展开。悬停后，在同一浏览器调用内核对原按钮、受控列表、标题、点击处理器及实际遮挡，再触发展开。展开过的分组在同一页复查。

### 任务与截止时间

- `blackboard.events` 处理测验、考试场次和安排变更。`core.content_tasks`、`submission`、`project` 识别正文任务、交付步骤与项目阶段。扫描只读取 VeriGuide 入口，不进入提交流程。
- `blackboard.gradebook` 为待办与成绩提供同一套课程校验、完整性判断和截止栏识别。读取前后核对同站同课，区分明确空态与尚未加载的页面。待办不改变筛选，不获取分数或教师反馈。课程学期明确时，浏览器只返回状态、公布标记和是否有分数，供 `grades_parsing` 判断旧学期遗留行。成绩命令在同一帧读取明细和总评，确认连续快照稳定且未缺项后才交给写入层。
- `blackboard.columns` 读取评分列，`core.column_plan` 核对归属、数量和时间。评分列只能替代有独立证据的详情读取，不能仅凭标题新增作业。`blackboard.deadlines` 读取 My Grades 和详情，`core.deadline_time` 核对多来源截止时间。
- 旧清单中的独立 My Grades 行若仍在同课稳定页面上、符合旧学期未评分排除条件，并且原题、日期、时刻均可唯一对应，允许迁移。仅凭名称或日期已过不能解除保护。复读公告或成绩页时发现截止候选或秒级精度缺失，按来源不完整处理。
- `core.due` 在写入前重新核对磁盘清单。扫描不完整时保留原文件，正常更新时迁移已确认的勾选并保留生成区外的笔记。脚本应按[待办扫描状态](scripting.md#待办扫描状态)决定能否使用本轮结果。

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

服务层通过 `launcher.open_page` 统一管理浏览器租约、Playwright 会话与独占标签页，按逆序释放资源。

`connect(p, session)` 作为上下文管理器使用，必须置于 `with sync_playwright() as p:` 块内。进入时通过 `ctx.new_page()` 为当前命令创建独立标签页，退出时仅关闭该命令自建的页面，保证 `page.close()` 在 Playwright 客户端退出前完成。

`browser/errors.py` 通过异常类 MRO 中的 `TargetClosedError` 类名与 Playwright 模块前缀识别浏览器意外断开，不触发 Playwright 导入。下载探测、下载通道、同步编排、待办扫描、状态采集、提交回执与登录流程的容错边界遇到断线异常时一律向上传播，由 `cli.py` 顶层统一转换为 `EnvironmentError_`（退出码 7）并给出中文修复提示。

### 下载版本核验与本地修改保护

源码位置：`src/bb_sync/blackboard/downloader.py`。

先通过 `HEAD` 探测文件名、体积和版本。缺少可信扩展名时用 `Range` 嗅探文件头。带版本标识且已知大小小于 10 MiB 的附件优先用一次完整 GET 同时取得正文和版本。其余附件优先通过浏览器原生下载流式写入。一个通道不可用时尝试另一通道，保留原生下载的连续失败保护。

浏览器原生下载连续 60 秒无字节增长时取消。已知大小时按 32 KiB/s 估算总时限，默认最短 600 秒、最长 1,800 秒，大小未知时用 600 秒。显式总时限优先。启动失败或停滞时仍可回退到整块 GET。若原生下载触及总时限时已接收至少 10 MiB、尚未收完，且按平均速度预计无法在整块 GET 时限内从头下载，则只报告该文件失败，不熔断后续文件的原生通道。

下载写入临时 `.part` 文件，不持有写入锁。校验完成后，同一课程的落盘和版本登记共用一个文件锁。先查其他来源，再复核目标的存在性、文件身份、时间戳和摘要。传输期间发生变化时保留原件，另存远端副本。新文件独占创建，只有可安全更新的已有版本才用 `os.replace` 替换。外部编辑器不受同步锁约束。

版本记录保存在 `BB_SYNC_HOME/downloads/<sha256>.json`，按课程根目录与附件 URL 隔离，保存本地路径、文件大小、SHA-256 摘要以及 `ETag` / `Last-Modified`。同步按以下规则决策：

| 本地文件状态 | 远端文件状态 | 处理行为 |
| --- | --- | --- |
| 未修改 | 已确认未更新 | 跳过正文下载 |
| 未修改 | 已更新 | 完整下载并校验后原子替换。若多个来源共用原文件，改用独立路径 |
| 已修改 | 未更新 | 保留本地修改，不覆盖 |
| 已修改 | 已更新 | 保留本地修改，远端版本按 URL 摘要另存并输出警告 |
| 本来源无历史版本记录 | 内容一致 | 无其他记录或与已登记的原文一致时可复用。若匹配的是另一来源的本地改稿，为本来源另存副本 |
| 无历史版本记录 | 内容不同 | 保留原文件，远端版本按 URL 摘要另存并输出警告 |

不同 URL 指向同一目标文件名且内容不同时，后续条目落盘到按 URL 摘要命名的稳定副本路径并写入各自版本记录，后续同步各自复用路径。下载校验拒绝三类异常响应：长度与 `Content-Length` 不符的文件、覆盖非 HTML 附件（含 `.csv` 等文本文件）的 HTML 登录拦截页、以及 `Content-Range` 未覆盖完整文件的 `206 Partial Content` 响应。

只有完整正文和版本来自同一次 GET，且下次探测的标识仍一致时，才能跳过正文。单独的 HEAD、嗅探或 Range 响应不能证明浏览器下载到的版本。旧缓存缺少 `body_bound` 标记时仍可用于定位和保护本地修改，但需要重新核对正文。浏览器原生下载无法取得对应响应头时，再次同步可能重复下载大文件。

已有原件和记录时，HEAD 与完整 GET 的标识发生冲突会阻止写入。HEAD 标识未变且没有体积变化证据时，无法绑定版本的不同正文另存待核对，原件和原记录保留。若预期非空却得到空响应，先尝试可用的备用通道。仍未取得正文时计入附件失败，不按真实空附件跳过。

多个来源曾共用路径时，若磁盘内容属于另一来源，则恢复当前来源缺少的版本。课程根目录的 `grades.md`、`announcements.md` 和 `.bb-sync-course.json` 不参与附件去重。旧缓存指向这些文件时也会被忽略。

### 港中深站点操作边界

`bb-sync` 仅适配香港中文大学（深圳）的三个站点，不为其他站点引入通用化假设：

- Blackboard（`bb.cuhk.edu.cn`）：`run`、`due`、`course list`、`status`、`grades` 仅执行只读访问；`grades --write` 只写本地课程目录的 `grades.md`。`submit` 默认预览，必须显式传入 `--yes` 才上传并点击提交，已有提交记录时需显式传入 `--resubmit --yes` 才点击 `Start New` 追加新 attempt。
- SIS（`vpn.cuhk.edu.cn` + `sis.cuhk.edu.cn`）：`sis course` 与 `sis cart` 仅执行只读查询；`sis add` 与 `sis remove` 仅修改 Enrollment Shopping Cart，不点击最终 Enroll，不影响已选上的课程。购物车表单通过当前帧 URL 提交，避免使用 PeopleSoft 页面中过期的 VPN 重写 token。
- OCTE（`octe.cuhk.edu.cn`）：`cte` 复用隔离 profile 中的 ADFS 登录态，读取 `localStorage.ACCESS_TOKEN` 后通过同源 `page.request` 调用 `/admin-api/cte/**` 接口（绕开前端页面的反调试拦截）。提交后不可撤回，提交前支持 `--dry-run` 预览。

## 开发与运维约束

- Windows（PowerShell）与 macOS（zsh / bash）均为一级目标平台，路径解析、后台进程参数与浏览器探测改动需同时覆盖两类系统。
- 课程资料受版权保护，下载目录（默认 `~/courses`）与本地临时调试目录（如 `courses/`、`.workbuddy/`）禁止提交到仓库或外传。
- 需要强制终止残留的隔离浏览器实例时，运行 `bb-sync browser stop` 经 CDP 正常退出，避免直接按 PID 杀进程留下失效的 `DevToolsActivePort`。
