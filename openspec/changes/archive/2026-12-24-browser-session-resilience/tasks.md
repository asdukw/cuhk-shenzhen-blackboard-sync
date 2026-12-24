# Tasks

## 1. 会话租约、锁基础设施与控制锁

- [x] 1.1 在 `src/bb_sync/browser/` 实现分离式租约文件：`BB_SYNC_HOME/.browser-profile/leases/<session_id>.lock`（仅承载独占锁的占位字节，不写 JSON）与 `<session_id>.json`（会话 ID、PID、浏览器、可执行文件、端口、headed 标记、开始时间），`session_id` 随机唯一；验证：新增离线单元测试在 tmp_path 下创建/读取/删除租约，断言路径隔离在 `BB_SYNC_HOME` 内、元数据与锁文件分离且 `.lock` 中无业务数据
- [x] 1.2 封装跨平台独占锁（POSIX `fcntl.flock` 非阻塞 / Windows `msvcrt.locking(fd, LK_NBLCK, 1)` 对占位字节加锁）与实例级短时控制锁 `leases/control.lock`（有界等待，超时抛 `EnvironmentError_` 退出码 7 并提示稍后重试），提供加锁/尝试加锁/释放关闭小接口，不引入新依赖；验证：单测覆盖「持锁时另一进程/句柄尝试加锁失败、释放后可取得」「锁文件被持有时其独立 `.json` 仍可读取」「控制锁等待超时错误语义」
- [x] 1.3 在控制锁内实现活跃/陈旧租约扫描与清理：逐个尝试非阻塞获取 `.lock`，成功则判定陈旧并删除 `.json` + `.lock`；失败则判定活跃并读取 `.json`，被锁但元数据缺失/损坏时保守视为活跃并告警，未持锁的损坏 `.json` 按陈旧清理；验证：单测覆盖「有锁判定活跃、无锁判定陈旧、损坏 JSON 按陈旧处理、被锁但元数据损坏保守不删」「两个并发扫描/清理与登记通过控制锁串行、互不删除对方租约（模拟 TOCTOU）」

## 2. 断线异常识别与全链路透传

- [x] 2.1 新增 `src/bb_sync/browser/errors.py`（仅标准库、顶层不导入 Playwright），实现 `is_target_closed(exc)`：遍历 `type(exc).__mro__`，仅当类名 `TargetClosedError` 且 `__module__` 为 `playwright._impl._errors` 或 `playwright.` 前缀时返回真；验证：单测覆盖「真实 Playwright 异常（按当前锁定版本实际类核实 `__module__`/MRO，uv.lock 当前为 1.63.0）识别为真」「其子类识别为真」「其他模块同名 `TargetClosedError` 识别为假」「helper 导入不加载 playwright，且 `--help`/`--version` 冷启动测试仍不导入 playwright/pydantic/rich」
- [x] 2.2 更新 `src/bb_sync/blackboard/downloader.py` 的 `probe()`、`_peek_head()`、`_try_browser_download()`、`_try_buffered()`：`except Exception` 命中 `is_target_closed` 时立即 `raise`；验证：新增单测用假 `TargetClosedError` 触发探测与下载步骤，断言异常立即抛出且不返回「下载失败」或不继续走 buffered 兜底，普通异常仍按原逻辑降级
- [x] 2.3 更新 `src/bb_sync/core/service.py` 的单文件下载、全局公告抓取、单课程 To Do 抓取、公告解析、状态采集（`collect_status` 单课容错）等 `except Exception` 分支透传断线；验证：新增单测分别伪造单文件中途断线与单课程断线，断言 `sync_course` / `_scan_due_items` / `collect_status` 不再吞错，并保留普通异常的原有降级断言
- [x] 2.4 更新 `src/bb_sync/blackboard/status.py`：`scrape_grade_rows()` 中包裹 `page.evaluate` 的 `contextlib.suppress(Exception)`、`_collect_area_links()`、`scrape_assignment_links()`、`enrich_receipt()` 与 `scrape_course_status()` 的单条/单课容错均识别并透传断线（`AuthError` / `PWTimeout` 等既有语义保持）；验证：单测覆盖内容区、成绩页 evaluate、回执补全路径的断线透传与普通异常降级
- [x] 2.5 更新 `src/bb_sync/blackboard/submitter.py` 中 `_first_present()`、`_body_text()`、`_accept_terms_if_needed()`、`_wait_confirmation()` 的 `page.reload` 等 `contextlib.suppress(Exception)` 边界，命中断线时立即抛出（可用小 helper 或改写 try/except）；验证：新增单测覆盖 `status.enrich_receipt()` 经 `existing_submission()` → `_body_text()` 的断线不被吞成「无已有提交/空回执」，并覆盖 `_first_present`、`_accept_terms_if_needed`、刷新路径的断线透传与普通异常兼容
- [x] 2.6 更新 `src/bb_sync/blackboard/login.py` 的 `do_login()`：在包装 `AuthError` 之前识别 `is_target_closed(exc)`，命中直接 `raise`（不包成 `AuthError`、浏览器已关闭时不再尝试截图/HTML 落盘）；其他登录异常继续保存调试现场并抛 `AuthError`，`_safe_url()` / `_dump_login_debug()` 等诊断兜底保持原语义；验证：新增单测断言登录途中 `TargetClosedError` 原样传出、普通异常仍为 `AuthError` 且写调试信息
- [x] 2.7 在 `src/bb_sync/cli.py` 顶层 `main()` 通用 `Exception` 兜底前懒加载识别 helper，将 `TargetClosedError` 映射为 `EnvironmentError_`（退出码 7）并输出中文断线原因与可操作提示，不打印 Traceback / issue 引导；验证：更新 `tests/test_cli_e2e.py` 与 `tests/test_units.py` 断言退出码 7、stderr 含断线提示且不含「未预期的错误」堆栈与 issue 链接，并跑现有冷启动测试确认 `--help`/`--version` 不导入 playwright/pydantic/rich

## 3. 会话租约编排、标签页隔离与调用点迁移

- [x] 3.1 改造 `src/bb_sync/browser/launcher.py` 的 `browser_session()` / `ensure_browser()`：在同一实例控制锁临界区内完成「扫描/清理租约 → 查看实例与显示模式/浏览器差异 → 决定复用、关闭重启或拒绝 → 登记本会话租约（先取得 `<session_id>.lock` 锁再写 `<session_id>.json`）」；退出时在控制锁内先清理自己的租约，再仅当无其他活跃租约且未 `--keep-open` 时经 CDP 关闭浏览器；并发存在活跃租约且需要切换模式/浏览器时抛 `EnvironmentError_`（退出码 7）；验证：新增离线单测模拟并发启动（控制锁串行：后到者看到先到者活跃租约，同模式复用不重复启动、异模式拒绝且 `stop_browser` 不被调用）、无并发时允许切换、退出时仅最后一方关闭浏览器、登记先锁后写元数据
- [x] 3.2 统一 `--keep-open` 语义：会话运行期持有活跃租约并参与并发判断，结束时只跳过关闭浏览器、仍释放/清理自己的租约；后续命令清理陈旧租约后可按模式复用或重启；验证：更新/新增单测断言 `keep_open=True` 退出后不留活跃租约、后续同模式复用、异模式无需等待即可切换，并保留现有 `test_browser_session_keep_open_skips_close` 断言
- [x] 3.3 明确 `stop_browser()` 在控制锁内执行 CDP `Browser.close`，显式停止命令不因存在活跃租约拒绝（与内部已持锁关闭路径共用不重复加锁的内部实现），并清理实例状态；验证：单测断言存在活跃租约时显式 `stop_browser` 仍关闭浏览器，`browser_session` 收尾路径不会重复获取控制锁死锁
- [x] 3.4 将 `connect()` 改为 `@contextlib.contextmanager`：每次 `ctx.new_page()` 创建独立标签页并 yield `(browser, ctx, page)`，退出时在内部 `finally` 只关闭自己创建的 page（清理失败用 suppress 不掩盖业务异常），且调用方必须在 `sync_playwright()` 上下文内使用；验证：新增单测用假 `contexts[0].new_page()` / `page.close()` 断言两并发会话返回不同页面、退出与异常路径均在 Playwright 上下文结束前关闭自有标签页、不关闭其他页面或浏览器
- [x] 3.5 迁移全仓 8 个 `connect()` 调用点到 `with launcher.connect(p, session) as (browser, ctx, page):`（置于 `sync_playwright()` 块内）：`src/bb_sync/core/service.py` 5 处（`run_sync`、`list_courses`、`run_due`、`submit_assignment`、`collect_status`）、`src/bb_sync/commands/sis.py` 2 处（`_lookup`、`_cart_action`）、`src/bb_sync/commands/cte.py` 1 处；同步更新测试中的 `connect` 假实现（`tests/test_units.py`、`tests/test_submit.py`、`tests/test_sis.py` 等）为上下文管理器；验证：全仓 grep 无遗留裸三元组 `connect(...)` 解包，相关单测与命令测试通过且断言页面在 Playwright 退出前关闭
- [x] 3.6 更新 `docs/architecture.md` 的浏览器后端章节，记录分离式租约文件、实例控制锁临界区、`--keep-open` 只保留实例、`connect()` 上下文与标签页隔离、断线识别/透传契约；验证：通读文档命令示例与现有约定一致，并运行现有浏览器启动/复用/停止相关单元测试确认契约

## 4. 集成验证

- [x] 4.1 运行离线全量门禁：`uv run pytest`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run pyright` 全部通过；若任何用例暴露旧断言与新语义冲突，修正对应测试并在 `CHANGELOG.md` 记录行为变化（含 `--keep-open` 租约语义与 `connect()` 调用方式变化）
- [x] 4.2 运行 `openspec validate browser-session-resilience --strict` 确认输出 valid，并检查 `proposal.md` / `design.md` / `tasks.md` / `specs/browser-session-lifecycle/spec.md` 四份文档语义一致、编号可读

## Workflow follow-up

- 实现完成后按 OpenSpec 流程归档该 change，并确认 `openspec/specs/browser-session-lifecycle/spec.md` 生成主规范。
- 提交前检查 `git status` / `git diff`，只 add 本变更相关文件。
