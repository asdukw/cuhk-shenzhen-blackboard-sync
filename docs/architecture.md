# bb-sync 架构与实现约定

本文面向修改 bb-sync 源码的人，讲清模块分工和五条**不能破**的实现约定（附理由）。
红线速记版在 [AGENTS.md](../AGENTS.md)；测试相关的约定见 [testing.md](testing.md)。

## 目录导航

| 路径 | 职责 |
| --- | --- |
| `src/bb_sync/cli.py` | 入口：Typer / Click 组装、全局选项、`LazyGroup` 延迟注册、统一异常兜底与退出码 |
| `src/bb_sync/context.py` | 全局 Context（`--json` / `--quiet` / `--verbose` / `--config`），惰性导入 |
| `src/bb_sync/paths.py` | `BB_SYNC_HOME`（默认 `~/.bb-sync`）与配置文件查找 |
| `src/bb_sync/creds.py` | keyring 凭据读写 |
| `src/bb_sync/commands/` | 子命令，一个命令一个模块：run / due / doctor / config / auth / course / sis / cte / submit / status / skill / browser |
| `src/bb_sync/core/` | config（分层加载）、config_store（行级 YAML 编辑）、service（同步编排）、content_tasks（正文作业解析）、submission（提交与免交表达）、project（项目阶段标识）、deadline_text（日期与分句）、deadline_time（多来源截止时间比对）、column_plan（评分列与详情回读决策）、due（待办兼容入口与写入）、timeouts（共享时限与轮询间隔）、status（提交状态纯解析）、skill（随包技能安装 / 更新）、doctor、output（Console 与语义色板）、errors（退出码）、help（help 样式）、update（版本检查） |
| `src/bb_sync/blackboard/` | login（ADFS SSO）、scraper（抓取兼容入口）、portal（课程）、todos（To Do）、announcements（公告读取与分发）、announcement_tasks 和 announcement_text（公告解析）、events（测验与考试场次变更）、content（目录遍历）、content_text（正文证据、分类和文件名）、page_state 和 js/（页面取样）、deadlines（My Grades 及原生作业的只读截止栏）、columns（课程评分列）、retry（只读单页重试）、downloader、submitter（作业代提交）、status（提交状态 / 回执只读查询）、models |
| `src/bb_sync/sis/` | SIS 经 VPN 与 ADFS 登录，只读查询课程与教学班，查看及增删购物车条目，解析站点结果 |
| `src/bb_sync/octe/` | 评教客户端与回答构造，预览不调用提交接口 |
| `skills/` | 标准 agent skill 源（供 GitHub、skills.sh、Magpie 发现）；wheel 构建时复制到 `bb_sync/skills/` |
| `src/bb_sync/browser/launcher.py` | 本机浏览器探测 / 分离启动 / CDP 接入、持久 profile、会话租约与实例控制锁 |
| `src/bb_sync/browser/errors.py` | 不导入 Playwright 的 `TargetClosedError` 识别 helper（守住入口冷启动） |
| `tests/` | 离线单元测试与进程内 CLI 测试。待办同步各模块的覆盖范围见[测试分层](testing.md#测试分层) |
| `scripts/debug_*.py` | 手工调试脚本，会真实登录 / 访问站点；不属于测试，不要在 CI 或非必要时运行 |
| `docs/` | [常见操作](usage.md)、[待办清单](due.md)、[配置](config.md)、[脚本](scripting.md)、架构（本文）和[测试](testing.md) |

## 待办列表与复查

`scan_home.HomeTodos` 按课程 ID 暂存本轮 To Do 结果。首次进入课程主页时，`content._read_menu` 在读取 To Do 的同时记录已见目录。两者分别判断快照是否完整。菜单重新导航时也复核 To Do，延续原来的行数、时刻和点击记录。菜单导航失败时仍可单独读取 To Do。课程首页直达本课目录时，菜单在取样前后核对站点、课程和目录 ID，To Do 仍须在课程主页读取。复查 Content 正文只遍历目录，不重置 To Do 的重试预算。

`page_state.list_snapshot` 在浏览器内判断首屏加载时间与空提示可见性。`retry.stable_view` 检查连续快照，`ReadCoverage` 在同页的局部重试间保留已见条目、未确认分组和尝试过的折叠组。To Do 逐组核对行数，缺少计数的空组不能默认算作零项。仅在课程主页识别到已知时间分组、明确正计数和唯一受控空列表时才尝试展开。悬停后，在同一浏览器调用内核对原按钮、受控列表、标题、点击处理器及实际遮挡，再触发展开。展开过的分组在同一页复查。课程范围、正文和历史任务的保护由 `core.service` 编排，`core.due` 在写入前重新核对磁盘上的清单。

课程门户的可见课程模块仍在加载时，不能只凭侧栏链接确认课程范围。目录显示空提示时，至少等到首屏加载满 3 秒再确认连续快照，非空目录沿用原有等待窗口。公告在同页取样和局部重试时按类型比较已识别的去重场次和作业数。同一日期的另一项仍在，不能抵消丢失的测验或作业。

## 依赖方向与待办写入

`core.content_tasks`、`blackboard.announcement_text` 和 `blackboard.announcement_tasks` 只解析数据。共用的日期候选、分句和提交语义在 `deadline_text` 与 `submission` 中，跨来源时间冲突由 `deadline_time` 裁决。导入这些解析模块不需要 Playwright。涉及抓取的编排在调用时从 `scraper` 取入口，目录遍历和公告列表通过 `page_state` 取样。两份列表脚本作为 UTF-8 包资源随 wheel 分发，首次使用时读取并缓存。

| 模块 | 修改哪种规则时看这里 |
| --- | --- |
| `due_identity`、`due_merge` | 标题与标识，跨来源合并、成绩匹配及分歧统计 |
| `due_history`、`due_history_content`、`due_history_notices`、`due_history_todos` | 旧清单读取、各来源缺失判断、范围和勾选恢复 |
| `due_format`、`due_markdown` | 读写共享的签名、标记与转义，清单分桶、排序、任务和证据行 |
| `due.update_due_markdown` | 写前重读，检查完整性和范围，恢复勾选，再决定预览、跳过、保持原样或同目录原子替换 |

## 扫描和失败处理

[服务入口](../src/bb_sync/core/service.py) 保留命令选项和公开接口。`run`、`due`、`course list`、`submit` 与 `status` 通过同一上下文管理器取得已登录的标签页。退出时先关闭标签页，再退出 Playwright，最后释放浏览器会话。登录或命令失败也遵循该顺序。

| 核对的问题 | 对应模块 |
| --- | --- |
| 本轮有哪些课程，何时读取各来源，如何保持课程顺序 | [scan_courses](../src/bb_sync/core/scan_courses.py) 组织本轮输入、读取成绩日期并按课程收集覆盖结果，最后统一排序任务 |
| 全局公告是否需要复查，能否替换旧公告 | [scan_notices](../src/bb_sync/core/scan_notices.py) 共用首读和复查入口，缺项时只补读一次，验证后按整课替换 |
| 菜单和 To Do 如何共用一次主页导航 | [scan_home](../src/bb_sync/core/scan_home.py) 按课程保留结果、重试次数和已见页面信息 |
| 正文、入口或交付要求是否缺失 | [scan_content](../src/bb_sync/core/scan_content.py) 读取目录、解析任务并比较两次完整快照 |
| 何时能跳过原生详情，怎样统计覆盖率 | [due_scan](../src/bb_sync/core/due_scan.py) 在正文复查前判断是否读评分列，之后按条目索引核对详情、检查历史缺失并生成每课的 `DueCoverage` |
| 根目录、附件和诊断 | [sync_files](../src/bb_sync/core/sync_files.py) 检查磁盘、分配目录、按 URL 去重并在复查时只补新链接。[sync_output](../src/bb_sync/core/sync_output.py) 展示同步统计、待办和证据 |

`due` 不下载附件。`run` 遇到多来源公告要等本课完整后再更新公告文件。各扫描模块不回引 `service`，抓取操作仍在调用时查找站点接口。

| 边界 | 允许的外部故障与处理 |
| --- | --- |
| 目录、公告页、To Do | `PAGE_READ_ERRORS` 包括 Playwright 读取错误、连接中断、超时和 `NetworkError`。页面关闭优先上抛，其他故障保留已确认的预览并标记来源不完整 |
| 公告初读、复查、单课补读与正文解析 | 仅将明确的 `NetworkError` 记为来源失败。缺少分组单独判断，页面字段在取样时校验 |
| My Grades、评分列、原生详情 | 另识别非法课程或作业 ID。评分列不可用时回读详情，成绩页或详情登录失效记为未读全。JSON 解码错误只在解码处转换 |
| 单个下载 | `DOWNLOAD_ERRORS` 限文件系统与网络错误、Playwright 错误和 `NetworkError`。记录单项失败并继续，失败时清理临时文件 |
| 状态查询 | 页面读取失败可跳过该课，全部失败退出 5。认证失败立即退出 3 |

内部编程错误交给 CLI 统一报告并退出 1，浏览器断线退出 7。失败时 stdout 留空。

## 超时与写操作

操作上限、轮询间隔和空列表观察期分别控制。普通只读页面遇瞬态错误可以等 500 毫秒重读一次。首屏至少观察 2 秒，空目录至少 3 秒，To Do 两个分区都为空时至少 3.2 秒。网络已空闲的快照需连续一致两次，未确认空闲时需三次。SIS 搜索每次轮询重新定位 PeopleSoft 帧，在结果区核对课程号和教学班列表，详情页还要匹配教学班。

作业点击提交前先读当前表单。点击发生后，即使等待跳转超时，也只核对当前页新增的成功标志，禁止再点或刷新。未确认时提示用户核对提交历史。SIS 购物车和 OCTE 提交也不使用只读重试。评教失败后的处理见[脚本约定](scripting.md)。

## 1. 输出通道：stdout 只放结果，stderr 只放诊断

- 所有输出走 `core.output.Console`，**禁止直接 `print`**。
- 诊断行需要强调时用 `console.line((文本, 样式), ...)` 并引用 `output.STYLE_*` 语义色板，
  不要在调用点新造颜色名。
- **不要打开 Rich markup**——诊断里到处是 `[new]`、`[作业]` 这类方括号文本，会被当成标签吃掉。
  着色在非 TTY、`NO_COLOR`、`--json` 下自动关闭。
- 非交互业务命令使用 `--json` 时，stdout 只放一个 JSON 文档，失败时留空，错误走 stderr。已有例外须保持兼容，例如 `config path` 输出纯文本，`doctor` 会在必查项失败时先输出体检报告再退出。详见[脚本约定](scripting.md#输出通道)。
- 新增命令或字段时，同步更新 [scripting.md](scripting.md) 的 JSON 结构表与对应测试。

## 2. 退出码语义化

可预期错误一律抛 `BbSyncError` 子类（`core/errors.py`），由自带的 `exit_code` 决定进程退出码：

| 退出码 | 含义 | 异常类型 |
| --- | --- | --- |
| 0 | 成功 | — |
| 1 | 未分类 | `BbSyncError` |
| 2 | 用法错误 | `UsageError` |
| 3 | 登录 / 凭据 | `AuthError` |
| 4 | 配置 | `ConfigError` |
| 5 | 网络 | `NetworkError` |
| 6 | 目标不存在 | `NotFoundError` |
| 7 | 环境依赖 | `EnvironmentError_` |
| 8 | 中断 | — |

不要用裸 `sys.exit(1)` 或临时整数代替错误类型；未捕获的意外异常统一归为 1，并把堆栈打到 stderr。
用户可见的错误信息要带可操作的 hint（下一步该敲什么命令）。

## 3. 冷启动：入口与 Context 不做重量级顶层导入

`cli.py` / `context.py` / `commands/__init__.py` 顶层不得导入 playwright、pydantic、rich 等，
命令模块按需延迟导入（`cli.py` 的 `LazyGroup`），保证 `--version` / `--help` 快速返回。
`tests/test_cli_e2e.py` 有对应回归防线，不要绕过。

## 4. 配置：四层优先级 + 注释保留

- 优先级：CLI 参数 > `BB_SYNC_<KEY>` 环境变量 > config.yaml > 内置默认。
- 配置文件优先使用 `--config` 指定的路径，其次是工作目录的 `config.yaml`，最后是 `BB_SYNC_HOME/config.yaml`。完整配置项见 [config.md](config.md)。
- `config set/unset` 通过 `core/config_store.py` 做**行级编辑**。使用 YAML 节点定位目标范围，保留注释和无关字段，禁止整份 YAML 重新序列化。
- 先编辑再校验，允许删除旧版产生的 `include: {}`。候选文本使用与读取相同的 `Settings` 校验，不合并环境变量。联动更新 `root` 时，在写入前准备并验证所有待写文件。
- 路径常量在 import 时快照，测试靠 monkeypatch 覆盖。

## 5. 浏览器后端：分离进程 + 自有 profile

浏览器就是用户机器上的 Chrome / Edge，由 `browser/launcher.py` 以
`--remote-debugging-port=0` 拉起，Playwright 只当 CDP 客户端。下面几条不能破：

- **跑完自动关**：默认命令结束（成功或失败）就关掉浏览器，不留后台进程。
  `browser_session` 的 finally 负责收尾，`--keep-open` 才保留实例供手动过 MFA
  或连续多次运行——不要在命令里留下没人管的浏览器。`--keep-open` 只保留浏览器
  实例，不保留活跃租约：进程退出后自己的租约仍会清理，后续命令在模式一致时复用、
  不一致时可直接重启。
- **多进程会话租约与控制锁**：活跃会话在 `BB_SYNC_HOME/.browser-profile/leases/`
  下落两个分离的文件——`<session_id>.lock` 只放一个占位字节并持有 OS 独占锁
  （POSIX `fcntl.flock` / Windows `msvcrt.locking`，不要把 JSON 写进锁文件，
  Windows 强制字节锁会阻止其他进程读取被锁区域），`<session_id>.json` 放会话元数据
  （PID、浏览器、可执行文件、端口、headed、开始时间）。实例级短时控制锁
  `leases/control.lock` 把「扫描/清理陈旧租约 → 检查实例并决定复用/重启/拒绝 →
  先拿 `<session_id>.lock` 再写 `<session_id>.json`」串行化；退出时在控制锁内清理
  自己的租约，仅在无其他活跃租约且未 `--keep-open` 时关闭浏览器。存在其他活跃
  会话而需要切换显示模式/浏览器时返回 `EnvironmentError_`（退出码 7），不强行
  重启打断对方。进程崩溃后内核自动释放锁，下次扫描按陈旧租约清理。显式
  `bb-sync browser stop` 仍直接走 CDP 关闭（不因活跃租约拒绝）。
- **标签页隔离**：`connect(p, session)` 是上下文管理器，每次调用 `ctx.new_page()`
  创建本会话独占标签页，退出时只关闭自己创建的页面；调用方必须把它写在
  `with sync_playwright() as p:` 块内，使 `page.close()` 在 Playwright 退出前执行。
- **断线语义化**：`browser/errors.py` 按异常类 MRO 的类名 `TargetClosedError` 与
  Playwright 模块名识别断线（不导入 Playwright）；下载探测/通道、同步与待办、
  状态采集、提交回执辅助函数遇到断线一律向上传播，`do_login()` 不再包成
  `AuthError`，最终由 `cli.py` 顶层转换为 `EnvironmentError_`（退出码 7）并输出
  可操作提示。
- **只读的 SIS 查询**：`sis course` 复用同一隔离 profile 登录 VPN 与 SIS，只读取
  Class Search / Class Detail，不进入选课购物车，也不提交或修改任何 SIS 数据。
- **SIS 购物车边界**：`sis cart` 只读；`sis add` / `sis remove` 只改 Shopping Cart，
  不点最终 Enroll，也不影响已正式选上的课。购物车表单通过当前帧 URL 提交，避免
  PeopleSoft 页面里过期的 VPN 重写 token 把结果导航到占位页。
- **分离**：进程独立于 CLI 存活（Windows 用 `CREATE_NO_WINDOW|CREATE_NEW_PROCESS_GROUP`，
  POSIX 用 `start_new_session`），命令跑到一半终端被关掉也不会把它带走，
  `--keep-open` 保留下来的实例下次运行直接复用。
- **端口自发现**：只认浏览器自己写下的 `DevToolsActivePort`，不要改成固定端口或自建注册表。
- **profile 隔离**：`--user-data-dir` 只能是 `BB_SYNC_HOME/.browser-profile/<chrome|edge>`，
  任何情况下不读不写用户日常使用的浏览器 profile。
- **关闭方式**：只能走 CDP 的 `Browser.close`（`stop_browser`），不要按 PID 杀进程——
  记录下来的 PID 可能已被系统回收。
- **无额外运行时**：不引入 Node / npm，也不要加回任何需要联网下载的浏览器依赖
  （国内网络下代价太高）。

## 常见坑

- 直接 kill 浏览器进程会留下失效的 `DevToolsActivePort`：下次启动虽会清掉，但 profile 可能
  没落盘，登录态白丢——关它只能走 `bb-sync browser stop`（CDP `Browser.close`）。
- Windows 与 macOS 都是主要目标平台，CI 三平台都跑；路径、后台进程和浏览器探测相关改动
  两个平台都要考虑。
- 浏览器后端不需要任何联网安装步骤；如果哪天又引入需要下载的组件，先想清楚国内网络下的代价。
- 下载目录默认 `~/courses`，课程资料有版权；禁止提交或外传 `courses/`、`.workbuddy/` 内容。
