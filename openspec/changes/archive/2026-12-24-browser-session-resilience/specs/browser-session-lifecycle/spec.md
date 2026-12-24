# browser-session-lifecycle Specification

## Purpose

定义本机 Chrome / Edge 共享浏览器实例的跨进程会话租约（分离的锁/元数据与实例控制锁）、并发冲突保护、标签页隔离与安全回收条件、`--keep-open` 语义，以及浏览器在命令执行中途关闭时的异常识别、快速失败与语义化退出行为，确保多进程同时使用 bb-sync 时不互相关停浏览器，且断线不会被误报成单文件下载失败、回执读取失败或登录失败。

## ADDED Requirements

### Requirement: 共享浏览器会话租约采用分离的锁文件与元数据文件

每次启动或接入浏览器后，系统 SHALL 在 `BB_SYNC_HOME/.browser-profile/leases/` 下为当前活跃会话建立租约，并 MUST 将操作系统锁与元数据分离：

- `<session_id>.lock` 只承载操作系统独占锁（进程持有锁的文件句柄直至会话结束），MUST NOT 在其中存放需要被其他进程读取的 JSON 元数据；
- `<session_id>.json` 存放会话元数据（会话 ID、PID、浏览器、可执行文件、端口、headed 标记与开始时间），读取元数据前先以加锁尝试判断对应锁文件是否被持有。

进程正常退出、异常退出或被强制终止后，对应租约 SHALL 被清理或自动判定为失效，避免阻塞后续命令。Windows 强制字节锁下，其他进程仍 MUST 能读取活跃会话的 `.json` 元数据而不因锁失败。

#### Scenario: 活跃会话的元数据与锁分离

- **WHEN** 一个会话持有 `<session_id>.lock` 的独占锁并写入 `<session_id>.json` 元数据，另一进程扫描租约
- **THEN** 它能通过尝试锁定 `.lock` 判断该会话活跃，并正常读取独立的 `.json` 元数据，不因锁区域被锁而读取失败

#### Scenario: 正常退出释放租约

- **WHEN** 一个 `bb-sync run` 会话在默认模式下结束并关闭浏览器
- **THEN** 其 `<session_id>.json` 与 `<session_id>.lock` 被移除，后续命令启动浏览器时不会认为仍有活跃会话占用

#### Scenario: 进程异常终止后的陈旧租约

- **WHEN** 一个进程在未执行收尾逻辑的情况下中止，留下了旧锁文件与元数据文件
- **THEN** 下一次命令在该会话锁文件上取得锁成功，判定为陈旧租约并清理对应 `.json` 与 `.lock` 后继续正常启动或复用浏览器

#### Scenario: 损坏元数据按锁状态分类处理

- **WHEN** 扫描发现一个未被任何进程持锁但内容损坏的 `.json` 文件，或发现被持锁但元数据缺失/损坏的租约
- **THEN** 前者按陈旧租约清理并告警，后者保守视为活跃租约、不删除其文件也不关闭浏览器

### Requirement: 实例级控制锁串行化租约判定、浏览器决策与登记

系统 SHALL 使用实例级短时控制锁（`.browser-profile/leases/control.lock`）把「扫描活跃租约并清理陈旧租约 → 检查当前浏览器实例并决定复用、重启或拒绝 → 登记本会话租约」放入同一独占临界区，并在命令执行主体期间释放该控制锁。本会话租约的登记 MUST 先取得并保持 `<session_id>.lock` 的独占锁，再写入 `<session_id>.json` 元数据。所有租约扫描、陈旧清理与登记 MUST 在同一控制锁内进行，以消除陈旧租约检测/删除的 TOCTOU 竞态。

#### Scenario: 两个进程同时启动不会都看不到活跃租约

- **WHEN** 两个 `bb-sync` 命令几乎同时启动并尝试接入共享浏览器
- **THEN** 第二个进程在实例控制锁上等待第一个进程完成「启动/复用浏览器并登记租约」后再决策，从而看到第一个进程的活跃租约，不会重复启动或关闭对方正在使用的实例

#### Scenario: 陈旧租约检测与清理无 TOCTOU

- **WHEN** 两个进程同时扫描到同一个疑似陈旧租约并尝试清理，或一个进程清理时另一个进程尝试登记租约
- **THEN** 控制锁保证这些操作串行执行，只有持锁者完成清理或登记，不会出现一方删除另一方刚登记的有效租约文件

#### Scenario: 租约先加锁后写元数据

- **WHEN** 一个会话在控制锁内登记自己的租约
- **THEN** 系统先创建/打开 `<session_id>.lock` 并取得独占锁且保持句柄，再写入 `<session_id>.json` 元数据；若期间崩溃，后续扫描因锁已释放而将该租约按陈旧清理

#### Scenario: 控制锁等待超时给出可操作错误

- **WHEN** 已有进程长时间占用实例控制锁导致新命令等待超过上限
- **THEN** 新命令以 `EnvironmentError_`（退出码 7）失败并提示稍后重试，不打印未预期堆栈

### Requirement: 活跃会话下的安全收尾与 `--keep-open` 语义

当至少还有一个其他活跃会话占用同一个浏览器实例时，会话正常结束、命令报错退出以及 `browser_session` 的 `finally` 收尾 SHALL NOT 执行关闭浏览器的动作；仅当不存在其他活跃会话且未指定 `--keep-open` 时，系统才在控制锁内关闭浏览器。

`--keep-open` SHALL 只保留浏览器实例，不保留活跃租约：进程退出时仍释放并清理自己的租约；进程结束后该会话不再是活跃租约，后续命令看到的是陈旧租约清理后的无并发状态。

#### Scenario: 并发会话下首个结束的命令不关浏览器

- **WHEN** 两个 `bb-sync` 命令同时复用同一浏览器实例，其中先完成的一方退出
- **THEN** 浏览器保持运行，仍在执行的另一方可以继续访问页面

#### Scenario: 最后一个会话结束时关闭浏览器

- **WHEN** 两个共享会话中的最后一个退出，且两者均未开启 `--keep-open`
- **THEN** 系统通过 CDP 关闭浏览器并清理运行状态

#### Scenario: 命令异常退出不误关他人的浏览器

- **WHEN** 一个会话报错退出，而另一个会话仍在共享该浏览器实例
- **THEN** 浏览器不被关闭，报错方仍按原错误语义结束命令

#### Scenario: `--keep-open` 只保留浏览器实例

- **WHEN** 用户以 `--keep-open` 运行命令并结束会话，之后没有其他活跃会话
- **THEN** 浏览器实例继续在后台运行，但该会话的租约文件被清理/判定为陈旧、不构成活跃租约；后续命令在显示模式一致时复用它，模式不一致时按无并发会话关闭并重启

#### Scenario: 运行中的 `--keep-open` 会话仍参与并发协调

- **WHEN** 一个 `--keep-open` 会话尚未退出时，另一个命令尝试并发复用或切换模式
- **THEN** 前者仍持有活跃租约，按普通会话参与模式冲突判断与收尾判断

### Requirement: 显示模式冲突不破坏进行中的会话

当浏览器已存在活跃会话，而新命令要求的显示模式（有窗口 / 无窗口）或浏览器可执行文件与当前实例不同，系统 SHALL 在检测到存在其他活跃会话时拒绝重启并返回可操作错误（`EnvironmentError_`，退出码 7），而不是关闭旧实例。

#### Scenario: 并发存在时拒绝切换模式

- **WHEN** 一个无窗口 `bb-sync run` 正在执行，另一个 `--headed` 命令尝试复用同一浏览器实例
- **THEN** 新命令以退出码 7 失败并提示已有会话占用 / 稍后重试，正在执行的会话不受影响

#### Scenario: 同时启动且模式不同由控制锁决定胜负

- **WHEN** 两个显示模式不同的命令几乎同时启动且初始没有浏览器实例
- **THEN** 控制锁保证先到者完成启动与租约登记，后到者看到活跃租约且模式不一致，于是拒绝切换并以退出码 7 失败，不关闭先到者的实例

#### Scenario: 无并发会话时允许重启切换模式

- **WHEN** 没有其他活跃会话（包括 `--keep-open` 进程已退出后的陈旧租约被清理后），且新命令需要切换显示模式或浏览器
- **THEN** 系统关闭旧实例、启动符合要求的新实例并继续执行

### Requirement: 每次会话使用独立标签页与共享的 bb-sync 专用 profile

每次接入共享浏览器实例时，系统 SHALL 为该会话创建独立的新标签页并在会话收尾时只关闭该标签页；并发会话 SHALL NOT 共享同一页面对象。页面清理 MUST 在 `sync_playwright()` 上下文退出之前完成（`connect()` 上下文在 `sync_playwright()` 代码块内部进入与退出，含异常路径），确保 `page.close()` 调用时 Playwright 连接仍有效。

浏览器配置目录 MUST 保持为所有会话共享的 bb-sync 专用 profile `BB_SYNC_HOME/.browser-profile/<browser>`（每个命令复用同一 profile 保存登录态，但各自使用独立标签页），不得读写用户日常使用的浏览器 profile。

#### Scenario: 并发命令各自导航互不干扰

- **WHEN** 两个命令共享同一浏览器实例并先后导航到不同 Blackboard 页面
- **THEN** 各自只操作分配给自己的新建标签页，不会抢占或改写对方的当前页面

#### Scenario: 会话结束关闭自有标签页

- **WHEN** 一个会话完成或报错退出，而浏览器因有其他活跃会话或 `--keep-open` 而继续保留
- **THEN** 在 Playwright 上下文仍存活时关闭该会话自己创建的标签页，不关闭其他会话仍在使用的标签页，也不关闭其他页面或整个浏览器

#### Scenario: 清理失败不掩盖原始异常

- **WHEN** 会话执行过程中抛出异常，退出 `connect()` 上下文时关闭标签页也失败（例如浏览器已关闭）或成功
- **THEN** 关闭标签页的收尾在 `sync_playwright()` 退出前执行，且收尾错误不会覆盖或吞掉原始业务异常

#### Scenario: 共享专用 profile 不变

- **WHEN** 任一命令启动或复用浏览器
- **THEN** `--user-data-dir` 始终指向 `BB_SYNC_HOME/.browser-profile/<browser>`，所有同一浏览器的会话共享该专用 profile，但不读写用户日常浏览器配置

### Requirement: 浏览器中途关闭时快速失败

在同步、公告抓取、公告解析、待办扫描、下载探测/下载通道、提交表单与状态采集、提交回执读取或登录等流程中，若底层浏览器或页面已被关闭并抛出 Playwright `TargetClosedError`，系统 SHALL 立即向上传播该断线，SHALL NOT 将其吞掉或归类为单个文件下载失败 / 单门课程失败 / 回执读取失败继续循环，也 SHALL NOT 在登录流程将其包装成 `AuthError`。

#### Scenario: 下载阶段断线不误报为单文件失败

- **WHEN** 在下载 `Tutorial 1` 等条目时浏览器已被关闭，探测请求抛出 `TargetClosedError`
- **THEN** 系统立即中止当前同步并报告浏览器中途关闭，而不是把该条目记录为「下载失败」并继续尝试其余条目

#### Scenario: 已有文件跳过逻辑不掩盖断线

- **WHEN** 多个 Lecture 已存在本地索引，而下载探测阶段浏览器被关闭
- **THEN** 系统不会把断线吞掉并让后续步骤延迟到下一门课才报未捕获堆栈

#### Scenario: 课程级与状态级容错边界透传断线

- **WHEN** 浏览器在公告抓取、待办扫描、单门课程同步或提交状态采集中途关闭（包括 `status.py` 中 `contextlib.suppress(Exception)` 包裹的页面操作与 `collect_status` 的单课容错）
- **THEN** 该断线立即中止命令，不被按「单门课失败」「公告解析失败」「内容区读取失败」等局部容错分支吞掉

#### Scenario: 提交回执与表单辅助函数不吞断线

- **WHEN** 状态采集的 `enrich_receipt()` 经 `existing_submission()` 调用 `_body_text()` 或表单纯辅助函数时浏览器被关闭，`submitter.py` 的 `contextlib.suppress(Exception)` 捕获到 `TargetClosedError`
- **THEN** 该异常从 `submitter.py` 与 `status.py` 向上传播，不会被显示成「无已有提交 / 空回执」或单条读取失败

#### Scenario: 登录途中断线不包装成 AuthError

- **WHEN** `do_login()` 执行登录流程时浏览器被关闭并抛出 `TargetClosedError`
- **THEN** `do_login()` 直接重新抛出该断线异常而不是包装成 `AuthError`，最终由 CLI 以退出码 7 报告浏览器中途关闭；其他登录失败仍按 `AuthError` 与调试产物语义处理

### Requirement: 断线异常识别契约不依赖顶层 Playwright 导入

系统 SHALL 通过轻量的标准库 helper 识别 Playwright `TargetClosedError`：检查异常类 MRO 中是否存在类名为 `TargetClosedError` 且 `__module__` 属于 Playwright 包（`playwright._impl._errors` 或 `playwright.` 前缀）的类，命中才判定为浏览器断线。同一名称但来自其他模块的异常 MUST NOT 被误判为断线。该识别契约 SHALL 以当前锁定的 Playwright 版本实测校验并纳入单测。

#### Scenario: 真实 Playwright 异常及其子类被识别

- **WHEN** 捕获到当前 Playwright 版本抛出的 `TargetClosedError`，或捕获到它的子类实例
- **THEN** 识别 helper 沿 MRO 判定其为断线异常

#### Scenario: 其他模块的同名异常不被误伤

- **WHEN** 项目或第三方模块定义了类名为 `TargetClosedError` 但 `__module__` 不属于 Playwright 的异常
- **THEN** 识别 helper 返回否，相关容错分支仍按普通局部错误处理

#### Scenario: 识别不触发顶层重量级导入

- **WHEN** CLI 入口执行 `bb-sync --version` / `bb-sync --help`，或普通路径导入识别 helper
- **THEN** 不导入 Playwright、pydantic 或 rich，帮助与版本命令保持快速返回

### Requirement: 断线退出码与可操作提示

当浏览器在命令执行中途被关闭导致 Playwright `TargetClosedError` 时，CLI 顶层 SHALL 将其转换为带语义退出码的环境错误（`EnvironmentError_`，退出码 7），并在 stderr 输出中文原因与可操作提示（例如避免手动关闭正在运行的浏览器、避免切换显示模式或并发执行冲突命令）。该场景 MUST NOT 打印未预期错误堆栈与提 issue 引导。

#### Scenario: 中途关窗返回退出码 7

- **WHEN** 用户在同步期间手动关闭了有窗口浏览器，使后续页面操作抛出 `TargetClosedError`
- **THEN** CLI 以退出码 7 结束，stderr 说明浏览器在中途被关闭并给出重试或排查提示，不输出 Traceback 或 issue 链接文案

#### Scenario: 登录或回执阶段断线同样返回退出码 7

- **WHEN** 浏览器在登录流程或提交回执采集阶段被关闭导致 `TargetClosedError`
- **THEN** 命令以退出码 7 结束并输出统一的浏览器断线提示，而不是登录 `AuthError` 的退出码 3 或局部「读取回执失败」降级

#### Scenario: 冷启动不因识别断线导入重量级模块

- **WHEN** 用户执行 `bb-sync --version` 或 `bb-sync --help`
- **THEN** 顶层入口不会为了识别 `TargetClosedError` 而导入 Playwright、pydantic 或 rich，帮助与版本命令保持快速返回
