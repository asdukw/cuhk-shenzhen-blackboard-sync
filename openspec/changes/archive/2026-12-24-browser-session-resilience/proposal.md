# 变更提案：浏览器会话并发协调与断线快速失败

## Why

2026-12-24 的真实运行暴露出共享浏览器会话机制在并发与异常传播上的两处结构性缺陷：

1. **浏览器关闭异常被吞掉并误报为单文件下载失败**。当共享浏览器在中途关闭时，[downloader.py](../../../src/bb_sync/blackboard/downloader.py) 的 `probe()`、`_peek_head()`、`_try_browser_download()`、`_try_buffered()` 与 [service.py](../../../src/bb_sync/core/service.py) 的单文件/单课程容错分支使用宽泛的 `except Exception` 吞掉了 Playwright `TargetClosedError`：有后缀的 Lecture 凭链接文本命中本地索引显示「已存在，跳过」，无后缀的 Tutorial 因 `HEAD`/`Range` 失败无法补全 `.zip` 后缀而匹配不到本地文件，进入下载后再次吞错并误报成「下载失败：Tutorial 1」等；直到下一门课 `DDA5002` 调用 `page.goto()` 时才崩溃，并由 [cli.py](../../../src/bb_sync/cli.py) 当成未预期 bug 打印完整堆栈与 issue 引导。同样的吞错也存在于 [status.py](../../../src/bb_sync/blackboard/status.py) 的 `contextlib.suppress(Exception)`、[submitter.py](../../../src/bb_sync/blackboard/submitter.py) 的回执/表单辅助函数；[login.py](../../../src/bb_sync/blackboard/login.py) 的 `do_login()` 则会把登录途中的断线统一包装成 `AuthError`（退出码 3）。
2. **多进程并发共享浏览器时互相破坏或关停**。[launcher.py](../../../src/bb_sync/browser/launcher.py) 下的所有命令共享同一个 profile、状态文件与首标签页（`ctx.pages[0]`），且 `browser_session` 退出时无条件调用 `stop_browser()`：同一时间运行第二个 `bb-sync` 命令（实测日志显示 `22:48:37` 与 `22:48:47` 两进程重叠）时，先行结束或切换 `--headed` 模式的一方会直接关掉另一方正在使用的浏览器，同模式复用时也会互相抢占同一个 tab。

随着用户或自动化代理（如并发执行 `bb-sync run` 与 `bb-sync status`）更频繁地调用 CLI，这类隐蔽互踩和误导性报错会直接影响可用性，因此现在需要规范化处理。

## What Changes

- **浏览器断线快速失败**：在下载探测/下载通道（`downloader.py`）、同步编排与待办扫描（`service.py`）、状态采集（`status.py` 含 `contextlib.suppress(Exception)` 边界）、提交回执/表单链路（`submitter.py`）等容错边界识别浏览器/页面关闭异常（Playwright `TargetClosedError`），不再将其当成单文件或单课程局部故障吞掉，而是立即向上传播以中止无效循环；`login.py` 的 `do_login()` 对断线不再包装成 `AuthError`，直接透传到顶层按退出码 7 处理。
- **断线异常识别契约**：新增不导入 Playwright 的轻量判定 helper，按异常类 MRO 中的类名 `TargetClosedError` 且 `__module__` 属于 Playwright 包来识别，避免误伤其他模块的同名异常；按当前锁定的 Playwright 版本验证。
- **断线错误语义化**：在 `cli.py` 顶层（保持冷启动规则，不在模块顶层导入 Playwright）将 `TargetClosedError` 统一映射为 `EnvironmentError_`（退出码 `7`），输出清晰的中文原因与修复提示（不要手动关闭运行中的浏览器，避免并发切换显示模式），不再打印未预期堆栈。
- **并发会话租约与清理**：`browser_session` 引入基于运行目录的会话租约，采用「锁文件与元数据文件分离」（`<session_id>.lock` + `<session_id>.json`）与「实例级短时控制锁」：
  - 控制锁把「扫描活跃租约/清理陈旧租约 → 决定复用、重启或拒绝 → 登记本会话租约」放入同一临界区；登记时先持有本会话锁文件再写元数据，消除两个进程同时启动都看不到活跃租约的竞态，以及陈旧租约检测/删除的 TOCTOU；
  - 本会话的租约锁由进程持有至退出，进程退出或被强制终止后内核自动释放，下一次扫描在控制锁内将未持锁的锁文件及其元数据判定为陈旧并清理；
  - `browser_session` 退出且未开启 `--keep-open` 时，仅当没有其他活跃会话占用了同一实例才执行 `stop_browser()`；若仍有其他会话在跑，则保留实例并在日志说明；
  - `ensure_browser` 需要因显示模式或浏览器可执行文件变化而重启实例时，若检测到还有其他活跃会话占用，立即抛出 `EnvironmentError_` 拒绝强行重启，而不是把正在运行的会话踢掉；
  - `--keep-open` 只保留浏览器实例，不保留活跃租约：进程退出后租约失效并被清理，后续命令可在模式一致时复用实例，模式不一致时按无并发会话重启。
- **标签页隔离与收尾**：`connect()` 改为上下文管理器，每次会话创建独立标签页并返回 `(browser, context, page)`，在 `sync_playwright()` 上下文内退出时关闭自己新建的标签页（不关闭其他进程仍在使用的页面或整个浏览器）；所有 8 个调用点同步迁移，避免并发复用同一实例时互相覆盖 `page.goto()` 导航。

## Capabilities

### New Capabilities

- `browser-session-lifecycle`：定义本机共享浏览器的会话租约（分离的锁/元数据与实例控制锁）、并发冲突保护、标签页隔离、安全回收条件、`--keep-open` 语义，以及浏览器中途关闭时的异常识别、快速失败与 CLI 退出码语义。

### Modified Capabilities

无（现有 `announcement-due-extraction` 与 `due-item-reconciliation` 仅覆盖待办提取与对账，不涉及浏览器会话生命周期）。

## Impact

- 代码：
  - `src/bb_sync/browser/launcher.py`（控制锁、分离的租约锁/元数据、临界区内复用/拒绝/启动与租约登记、独立标签页分配与回收、`connect()` 上下文管理器）
  - `src/bb_sync/browser/errors.py`（新增：纯标准库的 `TargetClosedError` 类名 + 模块/MRO 识别 helper，不导入 Playwright）
  - `src/bb_sync/blackboard/downloader.py`（探测与下载通道透传 `TargetClosedError`）
  - `src/bb_sync/core/service.py`（单文件、单课程、公告、待办、状态采集容错点透传 `TargetClosedError`，并适配 `connect()` 上下文管理器）
  - `src/bb_sync/blackboard/status.py`（内容区、成绩、回执采集与 `contextlib.suppress(Exception)` 边界透传 `TargetClosedError`）
  - `src/bb_sync/blackboard/submitter.py`（`_body_text` / `_first_present` / `_accept_terms_if_needed` / `_wait_confirmation` 等回执与表单链路的 `suppress(Exception)` 透传断线）
  - `src/bb_sync/blackboard/login.py`（`do_login()` 在包装 `AuthError` 前识别并透传断线）
  - `src/bb_sync/commands/sis.py`、`src/bb_sync/commands/cte.py`（`connect()` 改为上下文管理器后的调用点迁移）
  - `src/bb_sync/cli.py`（顶层异常捕获按类名/模块契约识别 `TargetClosedError`，转换为 `EnvironmentError_`）
- 测试：`tests/test_units.py`、`tests/test_cli_e2e.py`、`tests/test_status.py`、`tests/test_submit.py`、`tests/test_sis.py` 等补充离线回归测试并迁移 `connect()` 假实现（冷启动门禁、`TargetClosedError` 识别契约、各容错边界与 `do_login` 透传、退出码 `7`、控制锁串行化、陈旧租约清理、模式冲突拒绝、`--keep-open` 仅保留实例、tab 隔离与清理）。
- 文档：`docs/architecture.md` 补充多会话租约、控制锁与标签页隔离约定。
