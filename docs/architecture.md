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
| `src/bb_sync/commands/` | 子命令，一个命令一个模块：run / due / doctor / config / auth / course / sis / submit / status / skill / browser |
| `src/bb_sync/core/` | config（分层加载）、config_store（行级 YAML 编辑）、service（同步编排）、content_tasks（正文作业解析）、submission（提交与免交表达）、project（项目阶段标识）、deadline_time（多来源截止时间比对）、column_plan（评分列与详情回读决策）、due（跨来源合并与待办生成）、status（提交状态纯解析）、skill（随包技能安装 / 更新）、doctor、output（Console 与语义色板）、errors（退出码）、help（help 样式）、update（版本检查） |
| `src/bb_sync/blackboard/` | login（ADFS SSO）、scraper（课程、公告和 To Do）、events（测验与考试场次变更）、content（共用目录遍历、正文和附件链接提取）、deadlines（My Grades 及原生作业的只读截止栏）、columns（课程评分列）、retry（只读单页重试）、downloader、submitter（作业代提交）、status（提交状态 / 回执只读查询）、models |
| `src/bb_sync/sis/` | SIS 课程查询：VPN + ADFS 登录、Class Search / Class Detail 只读抓取、结果模型与纯解析 |
| `skills/` | 标准 agent skill 源（供 GitHub、skills.sh、Magpie 发现）；wheel 构建时复制到 `bb_sync/skills/` |
| `src/bb_sync/browser/launcher.py` | 本机浏览器探测 / 分离启动 / CDP 接入、持久 profile、会话租约与实例控制锁 |
| `src/bb_sync/browser/errors.py` | 不导入 Playwright 的 `TargetClosedError` 识别 helper（守住入口冷启动） |
| `tests/` | 离线单元测试与进程内 CLI 测试。待办同步各模块的覆盖范围见[测试分层](testing.md#测试分层) |
| `scripts/debug_*.py` | 手工调试脚本，会真实登录 / 访问站点；不属于测试，不要在 CI 或非必要时运行 |
| `docs/` | 用户与开发者文档：`config.md`、`scripting.md`、`architecture.md`（本文）、`testing.md` |

## 待办列表与复查

`service._HomeTodos` 按课程 ID 暂存本轮 To Do 结果。首次进入课程主页时，`content._read_menu` 在读取 To Do 的同时记录已见目录。两者分别判断快照是否完整。菜单重新导航时也复核 To Do，延续原来的行数、时刻和点击记录。菜单导航失败时仍可单独读取 To Do。课程首页直达本课目录时，菜单在取样前后核对站点、课程和目录 ID，To Do 仍须在课程主页读取。复查 Content 正文只遍历目录，不重置 To Do 的重试预算。

`scraper.list_snapshot` 在浏览器内判断首屏加载时间与空提示可见性。`retry.stable_view` 检查连续快照，`ReadCoverage` 在同页的局部重试间保留已见条目、未确认分组和尝试过的折叠组。To Do 逐组核对行数，缺少计数的空组不能默认算作零项。仅在课程主页识别到已知时间分组、明确正计数和唯一受控空列表时才尝试展开。悬停后，在同一浏览器调用内核对原按钮、受控列表、标题、点击处理器及实际遮挡，再触发展开。展开过的分组在同一页复查。课程范围、正文和历史任务的保护由 `core.service` 编排，`core.due` 在写入前重新核对磁盘上的清单。

课程门户的可见课程模块仍在加载时，不能只凭侧栏链接确认课程范围。目录显示空提示时，至少等到首屏加载满 3 秒再确认连续快照，非空目录沿用原有等待窗口。公告在同页取样和局部重试时按类型比较已识别的去重场次和作业数。同一日期的另一项仍在，不能抵消丢失的测验或作业。

## 1. 输出通道：stdout 只放结果，stderr 只放诊断

- 所有输出走 `core.output.Console`，**禁止直接 `print`**。
- 诊断行需要强调时用 `console.line((文本, 样式), ...)` 并引用 `output.STYLE_*` 语义色板，
  不要在调用点新造颜色名。
- **不要打开 Rich markup**——诊断里到处是 `[new]`、`[作业]` 这类方括号文本，会被当成标签吃掉。
  着色在非 TTY、`NO_COLOR`、`--json` 下自动关闭。
- `--json` 时 stdout 有且仅有一个 JSON 文档；出错时 stdout 保持为空，错误走 stderr。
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
- 配置文件查找：CWD 优先，其次 `BB_SYNC_HOME/config.yaml`；完整配置项见 [config.md](config.md)。
- `config set/unset` 通过 `core/config_store.py` 做**行级编辑**，必须保留注释与未知键；
  不要改成整份 YAML 重写。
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
