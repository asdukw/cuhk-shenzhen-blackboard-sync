# Design

## Context

见 `proposal.md`「Why」。当前实现约束：

- `src/bb_sync/browser/launcher.py` 中 `browser_session()` 的 `finally` 无条件 `stop_browser()`；`ensure_browser()` 在显示模式 / 可执行文件变化时直接 `stop_browser()` 后重启；`connect()` 取 `ctx.pages[0]` 作为共享页并返回裸三元组。
- 现有命令均以 `with browser_session(...) as session, sync_playwright() as p:` 进入，退出顺序是 `sync_playwright()` 先于 `browser_session` 的 `finally`，因此页面清理不能在 `browser_session` 收尾里调用 `page.close()`。
- `connect()` 在全仓共有 8 个调用点：`src/bb_sync/core/service.py` 5 处（`run_sync`、`list_courses`、`run_due`、`submit_assignment`、`collect_status`）、`src/bb_sync/commands/sis.py` 2 处（`_lookup`、`_cart_action`）、`src/bb_sync/commands/cte.py` 1 处。
- `src/bb_sync/blackboard/downloader.py`、`src/bb_sync/core/service.py`、`src/bb_sync/blackboard/status.py`、`src/bb_sync/blackboard/submitter.py` 的容错分支用宽泛的 `except Exception` / `contextlib.suppress(Exception)` 吞掉包括 Playwright `TargetClosedError` 在内的失败；`src/bb_sync/blackboard/login.py` 的 `do_login()` 把登录途中任何异常统一包成 `AuthError`。
- `src/bb_sync/cli.py` 顶层不对 Playwright 异常做语义映射，`TargetClosedError` 落入「未预期错误」分支；项目 `AGENTS.md` 要求入口模块顶层不得导入 playwright / pydantic / rich，`--version` / `--help` 冷启动有回归测试守卫。
- 运行期目录由 `bb_sync.paths.BB_SYNC_HOME`（默认 `~/.bb-sync`）快照而来；浏览器 profile 在 `.browser-profile/<chrome|edge>`，状态在 `.browser-profile/session.json`。当前 `uv.lock` 锁定 Playwright 1.63.0。

## Goals / Non-Goals

**Goals:**

- 多进程同时运行 `bb-sync` 命令时，不互相关闭共享浏览器，不因模式切换踢掉正在执行的会话，不互相抢占同一标签页。
- 浏览器在命令途中被关闭时立即失败，不把断线误报成单文件下载失败、单门课程失败、回执读取失败或登录失败。
- UI 层将断线映射为 `EnvironmentError_`（退出码 7）并给出可操作提示，不把已知断线打成未预期 bug 堆栈。
- 改动全程离线可测；不引入新的外部运行时依赖。

**Non-Goals:**

- 不引入每进程独立浏览器进程/profile 池（会破坏登录态复用与冷启动收益）。
- 不修改用户日常浏览器 profile、不按 PID 杀浏览器进程（继续只走 CDP `Browser.close`）。
- 不改变 Blackboard / SIS / OCTE 站点的业务流程、抓取选择器与下载通道策略（Cli 浏览器通道 + 整块兜底回退依然保留）。
- 不把普通网络超时（`PWTimeout`）、HTTP 4xx/5xx 或未打开页面的普通 `RuntimeError` 重新归为断线；`login.py` 里仅用于生成错误诊断的 `_safe_url()` / `_dump_login_debug()` 的兜底捕获也不改变语义。

## Decisions

### D1：租约采用「锁文件与元数据文件分离」

在 `BB_SYNC_HOME/.browser-profile/leases/` 下每个活跃会话拆成两个文件：

- `<session_id>.lock`：只承载操作系统锁的文件（内容为一个占位字节，如 `\0`），进程打开后对字节 0 长度 1 加独占锁并保持文件描述符打开直至会话结束。`session_id` 用进程内随机唯一值（如 UUID），避免并发会话撞名。
- `<session_id>.json`：元数据（`session_id`、`pid`、`browser`、`executable`、`port`、`headed`、`started_at`），只在持有实例控制锁时读写，不承载任何锁。读取元数据前先测试对应 `.lock` 是否被持有。

拆开的理由：Windows `msvcrt.locking` 是**强制字节锁**，其他进程读取被锁区域会直接失败；把 JSON 与锁放同一文件会导致扫描方无法读取活跃会话的元数据。分离后扫描方可以安全读取 `.json`，锁只用于存活判断。

锁抽象封装跨平台实现（POSIX `fcntl.flock` 非阻塞独占；Windows `msvcrt.locking(fd, LK_NBLCK, 1)`，打开时先写入占位字节并 `seek(0)`），对外提供「尝试加独占锁（成功/被占）」「释放并关闭」「持有锁的文件句柄」三种小操作，不引入新依赖。

放弃：仅靠 `session.json` 单文件 + PID 存活探测。PID 复用会误判；并发写同一文件易损坏；且无法跨平台原子判活。
放弃：引入 SQLite / 第三方锁库。当前只需目录内少量文件与系统原生锁，避免新依赖。
放弃：`bb-sync browser stop` 之外新增守护进程/注册表。违背「分离进程 + 最小运行时」约定。

### D2：实例级短时控制锁串行化「判活→决策→登记」

新增 `leases/control.lock` 作为同一浏览器实例的实例级短时控制锁，所有租约扫描、陈旧清理、模式决策、浏览器启动/关闭与租约登记都必须先独占持有它；它只在决策与登记期间持有（包含必要的浏览器启动等待），命令执行主体期间不持有。获取采用有界等待（等待上限需覆盖一次浏览器启动等待并有明确超时错误，超时抛 `EnvironmentError_` 退出码 7 并提示稍后重试）。持有控制锁时调用内部实现关闭浏览器，避免重复加锁死锁；公开的 `stop_browser()` 自行获取控制锁。

**会话启动临界区（同一控制锁内顺序执行）：**

1. 扫描 `leases/*.lock`，逐个尝试非阻塞获取该会话的独占锁：
   - 获取成功（未持有）→ 陈旧租约：在仍持锁的短暂窗口内关闭句柄、删除对应 `.json` 与 `.lock`；该清理只在控制锁内进行，其他进程不能同时登记或清理同一租约，消除陈旧检测/删除的 TOCTOU。
   - 获取失败（被占用）→ 活跃租约：读取对应 `.json` 作为元数据；若被锁但元数据缺失/损坏，保守视为活跃租约并告警，不关闭浏览器、不删除文件。
   - 未持锁的损坏/缺失元数据按陈旧租约清理，忽略并告警。
2. 在控制锁内查看当前浏览器实例（`current_session()`）与要求的浏览器可执行文件 / 显示模式：
   - 实例在跑且与要求一致 → 复用，不关闭、不重启。
   - 实例在跑但模式或浏览器不同：若存在其他活跃租约 → 立即抛 `EnvironmentError_`（退出码 7，提示已有其他 bb-sync 会话正在使用浏览器，请等待结束或稍后切换模式）；若没有其他活跃租约 → `stop_browser` 语义关闭旧实例，再启动新实例。
   - 没有实例在跑 → 启动新实例（无论是否存在其他活跃租约，旧会话的浏览器已不可用，恢复启动不阻塞；旧活跃租约仍保留其锁文件直到其进程退出）。
3. 登记本会话租约：**先**创建/打开本会话 `<session_id>.lock` 并取得独占锁、保持句柄打开，**再**写入 `<session_id>.json` 元数据；两步均在控制锁内完成。若在登记期间崩溃，控制锁由内核释放，下一次扫描看到本会话 `.lock` 未被持有，按陈旧租约连同可能残留的 `.json` 一起清理。
4. 释放控制锁，开始执行命令，会话期间持续持有自己的租约锁。

由于控制锁覆盖「检查活跃租约 → 决定复用/关闭/启动/拒绝 → 登记本会话租约」，两个进程同时启动时后到者一定等到先到者登记完成后再决策，不会都看不到活跃租约；也不会出现扫描方误删另一进程刚登记的租约文件的竞态。

**会话退出临界区：**

1. 命令的 Playwright 上下文已结束，自有页面已由 `connect()` 上下文清理（见 D4）。
2. 获取控制锁，删除自己的 `<session_id>.json`，然后解锁/关闭并删除自己的 `<session_id>.lock`。
3. 重新扫描其他活跃租约：若存在其他活跃租约，保留浏览器实例；若不存在其他活跃租约且未指定 `--keep-open`，执行 CDP `Browser.close`（并清理实例状态文件）；若指定 `--keep-open`，保留浏览器实例。最后释放控制锁。

**显式 `stop_browser()`：** 语义保持「用户明确要求关闭后台浏览器」，获取控制锁后直接走 CDP `Browser.close`，不因存在活跃租约拒绝，也不新增 `--force`。正在执行且共享该实例的其他会话若随后遇到 `TargetClosedError`，按 D5 快速失败并提示原因。

放弃：让第二个切换模式的进程把旧实例关掉再开。这恰好会打断第一个正在同步的会话，直接违背本变更目标。
放弃：仅在 `ensure_browser()` 之后无锁登记租约。两个同时启动的进程都看不到活跃租约，切换模式时会互相关掉对方实例。

### D3：`--keep-open` 只保留浏览器实例，不保留活跃租约

进程结束时其租约锁必然被内核释放，因此 `--keep-open` 不能也不应保留「活跃租约」。统一语义：

- 会话运行期间，`--keep-open` 会话与其他会话一样持有活跃租约，参与模式冲突判断与收尾判断。
- 会话结束（正常或异常）时，`--keep-open` 只跳过关闭浏览器，仍清理自己的租约文件；浏览器实例按 profile/状态保留。
- 进程结束后若没有其他活跃会话，后续命令看到的是陈旧租约（清理后按无活跃租约处理）：要求的浏览器与显示模式一致时复用现有实例，不一致时允许关闭并重启，不会以「有活跃会话占用」为由拒绝。
- 若 `--keep-open` 会话结束时仍有其他活跃会话，浏览器同样因其他活跃租约而保留；其他会话的租约不受影响。

### D4：每次会话独占自己的新建标签页，`connect()` 改为上下文管理器

`connect(p, session)` 改为 `@contextlib.contextmanager`，yield `(browser, ctx, page)`：

- 每次调用都通过 `ctx.new_page()` 创建新标签页，不再复用 `ctx.pages[0]`；共享的 `ctx` 保留 cookie/登录态/代理，与共享 profile 的既有浏览器约束一致。
- 退出 `connect` 上下文时在内部 `finally` 关闭自己新建的 `page`（清理失败用 `suppress` 兜住，不掩盖业务异常），不关闭 context 中其他页面（启动参数里的 `about:blank` 初始页或其他会话的标签页），也不关闭浏览器。
- 调用方必须把 `with connect(p, session) as (browser, ctx, page):` 写在 `with sync_playwright() as p:` 代码块内部。原因：`with browser_session(...) as session, sync_playwright() as p:` 的退出顺序是 `sync_playwright()` 先结束，之后才执行 `browser_session` 的 `finally`；若把 `page.close()` 放进 `browser_session` 收尾，此时 Playwright 已停止，页面/浏览器连接已不可用。内层 `connect` 上下文在 `sync_playwright()` 仍存活时退出（含异常路径），保证 `page.close()` 真正执行。
- 全仓迁移 8 个调用点：`service.py` 5 处（`run_sync`、`list_courses`、`run_due`、`submit_assignment`、`collect_status`）、`commands/sis.py` 2 处（`_lookup`、`_cart_action`）；`commands/cte.py` 1 处。不保留返回裸三元组的旧接口，避免漏改调用点；测试里的 `connect` monkeypatch 假实现同步改为上下文管理器。
- 放弃：在 `browser_session` 的 `finally` 里关闭页面（退出顺序错误）；放弃为每次会话新建 CDP 浏览器上下文（`ctx.browser.new_context` 会丢 cookie/登录态，迫使重新登录）。

### D5：`TargetClosedError` 识别契约与透传范围

**识别契约：** 新增 `src/bb_sync/browser/errors.py`（仅标准库、顶层不导入 Playwright），提供 `is_target_closed(exc: BaseException) -> bool`：

- 遍历 `type(exc).__mro__`，若存在类满足 `cls.__name__ == "TargetClosedError"` 且 `cls.__module__ == "playwright._impl._errors"` 或 `cls.__module__.startswith("playwright.")`，判为断线异常；这样既覆盖 Playwright 真实类，也覆盖其子类，同时不会误伤业务模块或其他第三方库里同名的 `TargetClosedError`。
- 在实现时用当前锁定版本（`uv.lock` 为 Playwright 1.63.0，测试以环境实际安装版本为准）核实该类的 `__module__` 与 MRO；若上游改名/改模块，只需调整 helper 一处，并用真实异常类做单测锚定。
- 不在入口模块顶层导入 Playwright，也不要求调用方 `isinstance`；`cli.py` 在异常处理路径懒加载 helper 即可保持冷启动。
- 放弃：直接 `from playwright... import TargetClosedError` 做 `isinstance`。会破坏 `cli.py` / 入口冷启动红线与现有冷启动测试。
- 放弃：只按 `type(exc).__name__` 匹配。会误伤其他模块同名异常。

**透传边界（命中 `is_target_closed` 立即 `raise`，其余局部失败仍按原逻辑降级）：**

- `downloader.py`：`probe()`、`_peek_head()`、`_try_browser_download()`、`_try_buffered()`。
- `service.py`：单文件下载、全局公告抓取、单课程 To Do 抓取、公告解析、状态采集（`collect_status()` 的单课容错）以及 `submit_assignment` 等依赖 `connect` 的编排。
- `status.py`：`scrape_grade_rows()` 中包裹 `page.evaluate` 的 `contextlib.suppress(Exception)`、`_collect_area_links()`、`scrape_assignment_links()`、`enrich_receipt()` 与 `scrape_course_status()` 的单课/单条容错。
- `submitter.py`：`_first_present()`、`_body_text()`、`_accept_terms_if_needed()`、`_wait_confirmation()` 的 `page.reload` 等所有 `suppress(Exception)` 边界。尤其 `status.enrich_receipt()` 会经 `existing_submission()` 调用 `_body_text()`，断线不能被这些辅助函数吞掉而显示成「无已有提交 / 空回执」。
- `login.py`：`do_login()` 的统一 `except Exception` 在落调试现场并包装 `AuthError` 之前先检查 `is_target_closed(exc)`，命中则直接 `raise`（退出码 7），不再包成 `AuthError`（退出码 3）；浏览器已关闭时跳过截图/HTML 落盘（不可靠）；其他登录异常继续按原有 `AuthError` + 调试产物语义处理。`_safe_url()` / `_dump_login_debug()` 这类只产出诊断信息的兜底保留 suppress。
- `cli.py`：顶层 `main()` 在通用 `Exception` 兜底前识别 `is_target_closed(exc)`（异常处理路径懒加载 helper），转换为 `EnvironmentError_` 并走既有 `BbSyncError` 输出分支（退出码 7），stderr 给中文原因与可操作提示（不要手动关闭运行中的浏览器、避免并发切换显示模式、稍后重试），不打印 Traceback / issue 引导。

放弃：继续让 `downloader.py` 吞掉断线再靠 `service.py` 检查统计。会导致同一轮里继续跑后面的无效请求、把断线误报成多个单文件失败；且下载器作为独立公开接口应有稳定的异常语义。

### D6：租约与并发逻辑做成可单测的纯函数 / 小门面

把租约路径解析、锁文件加解锁、元数据读写、活跃租约枚举与陈旧清理、控制锁上下文、标签页创建/关闭封装成模块内小类或函数；`browser_session()` / `ensure_browser()` / `connect()` 只做编排。测试用临时目录与假锁实现覆盖并发临界区、陈旧租约清理与 TOCTOU 防护，不依赖真实浏览器。

## Risks / Trade-offs

- [Windows 文件锁是强制锁，且各平台锁语义不同] → 锁只放在独立的 `<session_id>.lock` 占位字节上，不锁元数据 JSON；平台差异封装在单一锁抽象函数中；三平台离线测试验证「被持锁视为活跃、未持锁视为陈旧、锁文件被占时仍能读取独立元数据文件」的契约。
- [控制锁在大浏览器启动等待期间被持有，第二进程需等待] → 等待上限覆盖一次启动等待并给出明确超时错误（退出码 7 / 提示稍后重试）；锁只在启动决策与租约登记期间持有，不覆盖命令执行全程。
- [陈旧租约清理与登记的 TOCTOU] → 所有扫描/清理/登记都在实例控制锁内执行；扫描方必须先成功取得目标锁才删除，且会话 ID 随机唯一。
- [租约文件残留导致误判] → 以锁状态为主判据；被锁但元数据缺失/损坏时保守视为活跃（不误关）；未持锁的坏文件按陈旧清理并告警。
- [`--keep-open` 语义调整] → 文档与错误提示明确它只保留浏览器实例，不保留进程租约；后续命令在模式一致时复用，不一致时可直接重启。
- [并发会话共享同一浏览器但一个异常被手动关闭，另一个也报断线] → 双方都收到 `TargetClosedError` 并以退出码 7 报告，错误信息给出统一的「浏览器被关闭」提示与重试建议。
- [`connect()` 改成上下文管理器需迁移 8 个调用点与相关测试假实现] → 任务中逐个列出调用点与测试文件，不留兼容旧三元组返回的重载，编译/单测检查漏改。
- [按类名 + 模块/MRO 识别 `TargetClosedError` 依赖上游命名] → 以当前锁定 Playwright 版本单测锚定真实异常类；若上游改名或换模块，仅更新 `browser/errors.py` 一处及其测试。
- [每次新建标签页带来轻微资源开销与空标签页残留] → `connect` 上下文在 `sync_playwright` 存活期内关闭自有标签页；命令异常退出时同样执行，且关闭失败不掩盖原异常。

## Migration Plan

1. 实现后再发布前，按仓库常规修改 `CHANGELOG.md` 与 `docs/architecture.md`；版本提升沿用仓库约定（修正错误语义与并发保护，建议 minor 或 patch，提交前按贡献指南确认）。
2. 用户不需要迁移配置或数据：已有 `.browser-profile`、`session.json` 与登录态可继续使用；首次运行时自动创建 `.browser-profile/leases/`。
3. `--keep-open` 行为变化（不再保留活跃租约）在文档与变更记录中说明；现有命令参数不变。
4. 回滚：恢复旧版 `launcher.py` / `downloader.py` / `service.py` / `status.py` / `submitter.py` / `login.py` / `cli.py` / `commands/sis.py` / `commands/cte.py` 并移除新增错误判定模块即可；租约目录为运行期文件，旧版本忽略它，不破坏 profile 或登录态。

## Open Questions

无。可观测性字段保持原 JSON 契约不变；若后续需要暴露活跃会话数，另开变更并同步更新 `docs/scripting.md`。
