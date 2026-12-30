# bb-sync 重构执行计划

依据[重构初稿](refactor-plan.md) 和 2026-12-30 的本地工作树。起点为 `fix/due-async-loading` 分支 `cd19e1104d08` 加原有未提交改动。第一节及各阶段问题描述记录的是实施前的状态，行号及旧测试文件名均指当时的快照。实施结果见下表和[测试地图](testing.md)。

## 本地验收记录

在 macOS、Python 3.12.13 和已有的 uv 虚拟环境下执行。各批次先跑定向回归，再跑默认 pytest、Ruff 检查、Ruff 格式检查与 Pyright。表中各行四项均通过。并行批次的数字按各自或合并后的快照统计。离线页面单独收集，用一次性 Chrome 配置、离线上下文和内存路由验证，未登录学校站点。未改动原有依赖锁文件，未执行远端三平台 CI。

| 批次 | 默认 pytest | 核对结果 |
| --- | ---: | --- |
| B0 | 2,980 | 固定生成时间，原 12 个用例全部通过。向任务行、来源行分别插入错误日期，两组各 12 个均能失败。独立检出中包含测试与 HTML 夹具，另跑离线页面 151 项 |
| F1 | 2,991 | 模拟点击及导航超时、过期或缺少回执、断线。点击最多一次，点击后不刷新 |
| C1、P1、C2 的 SIS 和 OCTE 部分 | 2,994 | 课程地址与购物车请求目标不变。正文解析独立进程不加载抓取器与 Playwright |
| D1、C3 | 3,008 | 核对旧别名、独立任务和 SIS 换帧、旧结果、延迟加载与永久超时。SIS 以现有英文结果区为依据，仅在模拟帧中验证 |
| P2 | 3,010 | 双向导入解除，另跑离线页面 151 项。生产包跨模块私有导入和私有属性引用降为零 |
| D2、D3 | 各 3,010 | 799 个用例的 1,665 组 JSON 与清单对照一致。对照消除临时目录与更新时间差异，保留任务、证据、勾选、范围及覆盖统计 |
| P3 | 3,010 | JS 与迁出前运行时字节一致，新增公告换行、列表与链接回归。离线页面 152 项，wheel 资源核验通过 |
| C4、P4 | 3,024 | 评教新增 14 项，模拟客户端在当前命令模块安装并拦截真实浏览器探测。保留抓取门面 18 个导出和异常类型，离线页面 152 项，wheel 安装冒烟通过 |
| S1、C2 的 Blackboard 部分 | 3,024 | 单课扫描降至 37 行，108 组双课程输入对比一致。19 个站点模块的函数和类在常量还原后语法树一致，离线页面 152 项 |
| S2 | 3,024 | `run_sync` 降至 39 行。720 组双课程输入逐项核对会话、公告与补下载顺序，以及统计和诊断 |
| C5 | 3,062 | 新增 38 项。原 12 处宽捕获已收窄。两个旧模拟用例以前因不接受 `changes` 触发 `TypeError`，改为显式模拟 `NetworkError`。旧实现采用相同输入复跑后 1,665 组输出全部一致。另跑离线页面 152 项 |
| C3 补验 | 3,064 | 旧帧在搜索导航时失效，由新帧接手。普通超时不重复点击，两个新增用例均通过 |
| T1 | 3,064 | 原 218 项单元测试、501 项待办保护测试分入 21 和 10 个文件。318 个测试函数的语法树、全部参数 ID 和出现次数一致，31 个新测试文件分别独立通过。另跑离线页面 152 项和 wheel 安装冒烟 |
| S3 | 3,064 | 迁出公告复核、正文复查与共享主页，`service.py` 降至 726 行。离线页面 152 项，wheel 安装冒烟通过 |
| S4 | 3,071 | 独立逐课扫描，统一登录会话，归并目录与输出处理，`service.py` 降至 427 行。新增 5 项登录失败清理与 2 项公告复查回归。离线页面 152 项，wheel 安装冒烟通过 |

从 B0 到 T1，默认用例净增 84 项，离线页面净增 1 项。T1 只迁移用例。新增覆盖分布在提交回执、纯解析导入、课程主页与导入顺序、SIS 换帧与购物车、OCTE 输出、故障分流和公告渲染。T1 对照复用了同一输入的 799 个基线用例，1,665 组结果无差异。

### 实施边界

- `scraper.py` 从 2,239 行缩到 60 行，`due.py` 从 1,974 行缩到 165 行。`service.py` 经 S1、S2 和 C5 从 1,480 行缩至 1,108 行，再经 S3、S4 缩至 427 行。单课扫描步骤最长 47 行。`build_due_markdown` 由 141 行缩至 50 行。
- 500 行是评审参考。本轮服务拆分涉及的各模块均在 500 行内。`deadline_text.py`（531 行）集中维护依赖同一批正则的日期与分句规则，`content.py`（506 行）同时校验目录快照和共用主页。SIS 客户端保留原有会话、查课与购物车逻辑，本轮仅调整路径和等待。其余原有长模块未做全面拆分。
- 保留 CTE 零目标 JSON。部分失败改为 stdout 留空并通过 stderr 区分已处理与待核对课程。未添加评教配置、全局超时倍率或独立待办状态文件。
- 验收只覆盖本机离线环境。作业、购物车与评教写入均通过模拟对象验证。C4 初次试跑发现冷启动清理命令模块使替身失效，隔离浏览器启动尝试已中断，未建立会话。测试现会在每个用例获取实际命令模块，并在探测浏览器时强制失败。


## 一、初评时的核查结果与取舍

| 初稿中的判断 | 本地证据 | 对排期的影响 |
| --- | --- | --- |
| 各阶段要求检查全绿 | 默认 pytest 共 2,980 项，2,968 通过、12 失败。Ruff 检查和格式检查通过，Pyright 0 错误、0 警告 | 增加 B0，先建立可重复的测试基线 |
| `content_tasks` 依赖 11 个私有符号 | [content_tasks.py](../src/bb_sync/core/content_tasks.py) 的导入会连带加载 `scraper` 和 `playwright.sync_api`，已用新 Python 进程确认 | 将原 Phase 2 提前。保留对纯数据模型的合理依赖，编排层仍可调用站点公开接口 |
| 全仓库私有导入清零 | AST 查到生产代码 4 处私有导入、15 次符号引用，另有 5 处通过 `scraper._…` 访问。测试另有 6 处私有导入，含 CLI 白盒测试 | 生产代码同时查导入和属性访问。测试按调用目的迁移，避免为了过检查扩大公开接口 |
| 第一阶段统一超时与等待 | 在 `blackboard/`、`sis/`、`octe/` 统计到 41 处 `timeout=` 和 31 处 `wait_for_timeout(...)` 直接传入数字，不含默认参数、表达式与 JS | 分开处理操作上限、轮询间隔、最短观察期和写操作回执。相同的毫秒数可能承担不同职责 |
| `scraper.py`、`due.py`、`service.py` 膨胀 | 实测 2,239、1,974、1,480 行。`_scan_due_items` 207 行、`build_due_markdown` 141 行、`run_sync` 115 行 | 以依赖方向和可单测职责划分。保留初稿的 500 行模块、50 行扫描子函数作为评审目标，超出时说明剩余职责，不靠移动长函数达标 |

### 12 个失败来自同一个测试问题

[固定扫描日夹具](../tests/conftest.py) 将 `date.today()` 设为 2026-12-25。[渲染器](../src/bb_sync/core/due_markdown.py) 另用 `datetime.now()` 生成更新时间。[第一处断言](../tests/test_announcement_events.py) 和 [第二处断言](../tests/test_announcement_events.py) 在全文排除讲座改期日 `2026-12-30`，恰好匹配了当天的文件头。前面的作业日期、时刻和来源证据断言均已通过。

- 仅在测试进程中切换生成时间，同一组用例在 12 月 25 日全部通过，在 12 月 30 日全部失败。
- 临时副本仅调整两处断言，排除以 `> 更新时间：` 开头的行，默认套件 **2,980 项全部通过**。该试验先于 B0 正式修复。
- 显式收集 [离线页面套件](../tests/offline_due_pages.py) 得到 151 项。初评仅收集，实施后单独执行，结果见上表。默认 pytest 和现有 CI 都不会收集该文件。

## 二、首批工作

### B0　恢复可重复的基线　·　首个 PR

- [x] 记录 `git status --short` 和 `git diff --stat`。评审时已有 23 个已跟踪文件改动，初稿、执行计划、`tests/offline_due_pages.py`、`tests/fixtures/due_async.html` 未跟踪。先让既有修复及配套测试形成可复现的独立基线，保留当前工作树，避免把已有改动或 `uv.lock` 的差异夹进重构。
- [x] 仅在 `tests/test_announcement_events.py` 中将两处排除断言限定到待办正文。保留 JSON、证据和时刻断言。用生成日恰好等于排除日的样例验证，若该日期出现在任务或证据行，断言仍必须失败。保留生产端真实更新时间。
- [x] 运行第五节的四项检查。记录测试清单、环境和结果，后续比较以此为准。后续拆文件时，让 `fixed_scan_day` 在实际读取日期的模块上生效，或者显式传入参考日。
- [x] 首次改动页面逻辑前，在装有 Chrome 或 Edge 的机器上单独跑一次离线页面套件，记录已有异常。保证测试文件和 HTML 夹具在干净检出中同时可用。

### F1　防止导航超时触发第二次点击　·　独立缺陷修复

[`_click_submit`](../src/bb_sync/blackboard/submitter.py) 在点击后退出 `expect_navigation` 时若抛出 `PWTimeout`，外层抑制异常后会走到第二个 `page.click`。模拟页面复现了 **2 次点击调用**，未验证服务端是否收到两次提交。

- [x] 在 `tests/test_submit.py` 模拟首次点击成功、导航上下文退出时超时，直接测试真实的 `_click_submit`。另测正常导航、无整页跳转但有回执、始终无回执、浏览器断线。
- [x] 一次已确认的提交至多点击一次。点击后的结果不明时只核对回执，无回执提示用户核实并报错，禁止自动再次提交。维持默认预览零上传、已有记录保护和 `--resubmit` 的现有语义。
- [x] 只用模拟页面验收。此修复可以和解析工作并行，须先于提交路径的超时调整。若证据不足，冻结该路径的超时改动，继续其他批次。

## 三、主线与依赖

`B0 → P1 → P2 → P3 → P4` 处理文本和抓取。`P1 → D1 → D2 → D3` 处理清单。两组均完成后执行 `S1 → S2 → C5 → T1`。主线每个编号对应一次独立评审，超时、配置与异常策略另列在第四节。并行时由一方先合入共用夹具的改动，另一方更新后重跑测试。

### P1–P4　从正文解析到抓取门面

- [x] **P1　迁出日期与分句规则。** 先将日期格式、月份映射、`_make_date`、`_find_dated_parts` 及其依赖迁入 `core/deadline_text.py`，再迁分句、排除、变更及证据提取，切换两个调用方。`events.ADMIN_DEADLINE` 是间接依赖，共用规则下沉到同一纯文本层，避免复制正则。保留 `deadline_time.py` 的跨来源年份对齐、时刻比较和冲突裁决。系统截止栏拒绝缺年或歧义日期，公告可以按参考日跨年推断。用全新进程验证导入 `content_tasks` 不加载抓取器或 Playwright。
- [x] **P2　解除目录遍历与抓取器的双向引用。** [content.py](../src/bb_sync/blackboard/content.py) 在导入时调用 `scraper.list_snapshot`，[scraper.py](../src/bb_sync/blackboard/scraper.py) 又局部导入 `content._walk`。先迁出 `list_snapshot`、`wait_for_content`、`check_module_location` 等页面共用函数，更新 `content` 和 `deadlines`。在 `content` 中给 `find_files` 提供只返回附件的公开遍历入口，保留旧参数和返回值。门户常量改为公开名，同步更新 `login`、抓取器及测试。验证两种导入顺序、课程 URL 校验、分类和附件去重。
- [x] **P3　单独迁出两份 JS。** 在 `blackboard/js/` 放入 `todo_snapshot.js`、`announcement_entries.js`，以 `importlib.resources` 按 UTF-8 延迟读取并缓存。对比迁移前 Python 运行时的字符串。To Do 用原始串，公告用普通串，直接复制后者会改变换行和正则转义。保留 `list_snapshot` 在同一次取样中注入的 `nav`、`initial`、`visibleHint`，脚本须仍可作为括号内表达式调用。补测公告换行、列表和链接，验证折叠组和假空页，最后执行 wheel 验收。
- [x] **P4　按页面和解析职责迁移。** 分次迁出 `portal.py`、`todos.py`、`announcements.py`。若公告抓取和事件解析仍混杂，单独提取公告文本解析。分类、文件名、正文证据等共用函数放在无门面依赖的模块。`scraper.py` 保留原入口和同一个 `IncompleteDueError` 类，`service.scraper.*` 保持运行时查找。同步更新直接引用私有常量和函数的白盒测试，验证 `status` 的菜单读取、`run` 和 `due` 的主页共用与重试次数。

**P 组完成标准**　P1 结束时，`content_tasks` 从 `scraper` 导入的私有符号从 11 个降到 0 个。生产包内跨模块私有导入与通过已导入模块直接访问私有成员均归零，排除 `__version__` 等双下划线元数据。扫描要覆盖多行、别名、函数内导入和属性访问。测试不新增无理由的私有依赖。验证正文、公告、跨年、同日多时刻、取消和免交样例的输出未变。

### D1–D3　拆开合并、历史与渲染，保留一个写入口

- [x] **D1　先解开标题规则的循环。** [content_tasks.py](../src/bb_sync/core/content_tasks.py) 取用 `due.content_task_title`，[PendingContent.reduced](../src/bb_sync/core/due_history_content.py) 又回调 `content_tasks`。先迁出双方需要的标题与标识规则，再将合并、评分日期匹配、分歧统计放进 `due_merge.py`。新模块不回引 `due` 门面。对照旧数据的一对一别名兼容和新数据的同日独立任务，禁止仅凭日期或编号误合并。
- [x] **D2　独立历史读取和恢复。** `due_history.py` 负责旧格式迁移、扫描范围、各来源缺失判断和勾选恢复。让历史读取与渲染共用任务签名、标记和转义规则，避免双方各维护一份格式。保留 `_restore_checks` 对列表中 `review_reasons` 的更新，预览 JSON 也要呈现复核原因。核对跨学期同课程号、重复 ID、混合来源、任务和步骤勾选。
- [x] **D3　迁移渲染并保留写入顺序。** `due_markdown.py` 分开处理分桶排序、头部、任务行和来源证据。`due.py` 保留 `update_due_markdown`、旧布尔接口 `write_due_markdown` 与兼容导出，按实际调用补齐 `PendingTodos`、`PendingContent`、`pending_*`、`conflict_note`、`display_title` 等。写前重读磁盘，核对范围及缺失，恢复勾选，处理预览，比较去掉时间戳后的内容，最后在同目录原子替换。暂不增加 `.due-state.json`。

**D 组完成标准**　固定输入、扫描日和生成时间，比较重构前后的 JSON 与 Markdown。以 [待办保护测试](testing.md#待办同步) 里的 `test_prewrite_checks_same_id_again`、`test_file_io_failure_preserves_previous`、`test_dry_run_and_total_failure` 为必查用例。

| `due_file_status` | `due_complete` | 文件验收 |
| --- | --- | --- |
| `written` | 真 | 仅完整且覆盖原范围时更新，保留手写区、可匹配的勾选与课程范围标记 |
| `unchanged` | 真 | 仅更新时间变化时，字节和修改时间均不变 |
| `dry_run` | 真 | 只预览，既不创建也不改写 `due.md` |
| `skipped_scope` | 假 | 范围缩小，保留旧文件 |
| `skipped_incomplete` | 假 | 来源或关键证据缺失，保留旧文件，首次不建文件 |

预览也要先检查完整性与范围。两个跳过状态优先于 `dry_run`。缺失项复查、最初未建文件、写前被修改和替换失败均需独立覆盖。

### S1–S2　拆服务编排

- [x] **S1　将 [单课扫描](../src/bb_sync/core/scan_courses.py) 拆成可分别注入失败的步骤。** 保持下表顺序，每课返回条目与一份 `DueCoverage`。外层按输入课程顺序收集覆盖信息，最终统一排序条目。首轮保留异常处理语义。
- [x] **S2　拆 `run_sync`，核对 `run_due` 的不同职责。** 抽出公告延迟写入决策、目录同步及复查补下载。复查只补新 URL，混合来源公告等该课完整才写。浏览器会话和标签页仍由原上下文管理器关闭。`due` 不下载附件，所有课程三源全失败且无条目时退出 5、stdout 空。`run` 保持其下载统计和不完整预览语义。

| 单课步骤 | 必须保持的顺序和结果 |
| --- | --- |
| 读取来源 | 复用 `_HomeTodos` 已有结果、点击记录和重试预算。菜单失败仍可单读 To Do。区分来源不可用和确认空列表 |
| 评分列与正文复查 | 先按已有线索决定是否读评分列，再调用 `_verify_content`。评分列不可用则回读详情，旧冲突不能仅靠评分列消除 |
| 合并与详情 | 保留初次合并结果。详情按条目索引匹配，重复 ID 不串用。未核实的原生入口从初次结果重新合并成绩日期 |
| 缺失与统计 | 最后核对 To Do 及混合来源损失。逐字段比对 `due_coverage`，特别是课程顺序、复查与重试次数、详情页数、替代页数和事件变更 |

### S3–S4　T1 完成后追加的服务拆分

- [x] **S3** 将来源读取与复查拆至 `scan_notices.py`、`scan_content.py` 和 `scan_home.py`，分别为 194、160 和 108 行。保留整课替换、首读预览和同一主页的重试预算。
- [x] **S4** 由 `scan_courses.py`（172 行）组织各课输入与扫描顺序。`sync_files.py`（225 行）负责根目录及文件处理，`sync_output.py`（237 行）负责诊断输出。`service.py` 统一管理命令会话，保留全部 13 个公开入口和签名。各模块分工见[架构说明](architecture.md#扫描和失败处理)。

两批分别以 T1 后工作树为基线，逐项核对 800 个用例产生的 1,666 组 JSON 与 Markdown，统一临时路径与生成时间后无差异。另以 769 组离线模拟比较命令调用顺序、会话清理、诊断、重试、补下载、文件内容与是否改写。覆盖五种清单状态及退出码 0、1、3、5、6、7。

### T1　按职责整理测试

- [x] 先拆 `test_units.py` 的配置、抓取解析、下载、输出和错误处理，再按范围、勾选、多来源保护拆 `test_due_protection.py`。每次只移动一组，保留参数化、标记和隔离行为。共享夹具复用 `conftest.py`，普通辅助函数放到独立测试辅助模块。
- [x] 迁移前后对比 `uv run --offline --no-sync pytest --collect-only` 的用例清单。按路径映射核对函数名、参数 ID 和重复次数，单独列出新增用例。确保独立跑和全量跑都通过。更新 [测试地图](testing.md) 与 [贡献指南](../CONTRIBUTING.md)。此项可延期，不影响主线交付。

## 四、独立安排的清理与行为变更

| 工作 | 建议时机 | 实施边界与验收 |
| --- | --- | --- |
| C1　死代码与路径 | B0 后可并行 | 分别删除无调用的 `octe.client._unwrap`、合并 `SIS_HOMEPAGE` 别名。保持 VPN 重写地址和购物车使用当前帧 URL 的行为。核对 SIS 搜索、购物车拒绝提示及命令退出码 |
| C2　等值提取等待常量 | 按站点拆分，Blackboard 在 P4 后，提交路径在 F1 后 | 用 `core/timeouts.py` 收纳共用值，站点特有值留在站点模块。补查 `content`、`columns`、`deadlines`、`retry`。逐项比对原值、单位和调用次数。保留列表首屏 2 秒、空目录 3 秒、To Do 两个分区都为空时 3.2 秒的观察窗口。连续确认 2 或 3 帧。只读页面遇瞬态故障等待 500 毫秒，最多再读一次 |
| C3　SIS 条件等待 | C2 的 SIS 部分完成后，单独评审 | 用假时钟和可替换的 PeopleSoft 帧模拟旧结果、延迟新帧、永久超时。重新获取有效帧，确认是目标课程才继续。无可靠信号时保留有说明的轮询。购物车写入不纳入通用重试。全局 `BB_SYNC_TIMEOUT_SCALE` 留待有网络样本后再议 |
| C4　评教选项与输出 | 可先补离线测试，行为变更另发 PR | 初评时无 OCTE 专项测试。用假客户端覆盖零目标、筛课、背景选项缺失、多教师、预览零提交与部分失败。正式提交前通过 stderr 列出采用默认值的字段名，提示用 `--dry-run` 核对实际作答。不要在普通日志回显完整个人背景 |
| C5　收窄异常 | S2 后按故障来源逐批做 | 原 `service.py` 12 处宽捕获涉及内容、下载、公告、To Do、成绩、评分列、详情及状态查询。逐处记录允许降级的外部故障和行为，区分格式解析错误与内部错误，不能统一吞掉 `ValueError` 或 `RuntimeError` |

**评教的兼容性决策。** [问卷构造](../src/bb_sync/octe/survey.py) 在背景值不匹配时可能退回首项。[命令层](../src/bb_sync/commands/cte.py) 无目标时缺少 `dry_run`，部分失败时先输出 JSON 再抛错，与[脚本约定](scripting.md#L117)有差异。建议单列修复，失败摘要通过 stderr 保留已完成和待核对信息，避免误重试。变更前明确对现有脚本的影响。若引入 `cte_profile`，另行设计逐字段优先级、环境变量解析、行级编辑和配置导出，同步更新文档与随包技能。

**异常验收。** 先给旧测试中代表外部失败的 `RuntimeError` 标注真实来源，补充对应异常的注入测试。断线优先传播到 CLI 并退出 7，状态查询登录失败退出 3，单个下载失败仍能继续，必要来源缺失时不得覆盖清单。另测内部 `TypeError`、`AttributeError`、`KeyError` 能传至顶层并退出 1。用 `cli.main` 验证最终退出码和错误通道，避免只测服务层返回值。

## 五、验证与回退

以下命令从仓库根目录运行，适用于 macOS zsh / bash 与 Windows PowerShell。使用已同步依赖的开发环境。首次准备按贡献指南运行 `uv sync`。本次基线在 macOS 的 Python 3.12.13 虚拟环境下使用 `uv run --offline --no-sync`，未更新依赖。

### 每批先跑相关用例，再跑全套

以下为拆分前的测试路径。T1 后请按[测试地图](testing.md)选择拆分后的文件。

| 批次 | `tests/` 下的重点文件 |
| --- | --- |
| B0、P1 | `test_announcement_events.py`、`test_content_tasks.py`、`test_deadline_time.py`、`test_columns_and_deadlines.py` |
| P2–P4 | `test_content_scan.py`、`test_units.py`、`test_status.py`、`test_announcement_events.py`。另跑离线页面，P3 起再检查打包 |
| D1–D3、S1–S2、C5 | `test_due_protection.py`、`test_columns_and_deadlines.py`、`test_content_scan.py`、`test_announcement_events.py`、`test_units.py`、`test_cli_e2e.py` |
| S3、S4 | `test_sync.py`、`test_service_disconnect.py`、`test_service_errors.py`、`test_content_scan.py`、`test_due_recheck.py` 和[待办保护测试](testing.md#待办同步)，另跑全部离线页面与安装冒烟 |
| F1、C1–C4 | 按范围跑 `test_submit.py`、`test_sis.py`、`test_status.py`、`test_cli_e2e.py` 和新增 OCTE 测试，涉及页面时补离线页面验收 |

下列命令单独运行 B0 的 12 个参数化用例。夹具已固定会触发旧问题的生成日期。

```shell
uv run --offline --no-sync pytest tests/test_announcement_events.py -k "test_numeric_deadline_after_unrelated_change or test_lecture_change_before_two_content_deadlines"
```

P1 完成后在新进程检查纯解析模块的导入。

```shell
uv run --offline --no-sync python -c "
import sys
from bb_sync.core import content_tasks, deadline_text
assert 'bb_sync.blackboard.scraper' not in sys.modules
assert not any(n == 'playwright' or n.startswith('playwright.') for n in sys.modules)
"
```

每个代码 PR 提交前均执行项目四项门禁。合入前核对三平台 CI 与安装冒烟测试结果。遵循 [AGENTS.md](../AGENTS.md) 与 [架构约定](architecture.md) 的输出分流、语义退出码、冷启动、配置行级编辑及浏览器隔离要求。

```shell
uv run --offline --no-sync pytest
uv run --offline --no-sync ruff check .
uv run --offline --no-sync ruff format --check .
uv run --offline --no-sync pyright
```

保留 `test_help_and_version_do_not_import_heavy_modules` 的独立进程检查。对 `run` 和 `due` 分别核对成功时 stdout 只有一个 JSON 文档、失败时 stdout 为空、诊断走 stderr。核对 `due` 的 `items` 与 `run` 的 `due_items`、`failed` 的不同含义，以及两个命令共用的 `due_coverage`。配置改动须保留注释、未知键及 CLI、环境变量、配置文件、内置值的优先级。

### 页面与打包的附加验收

页面改动按 [离线浏览器验收说明](testing.md) 显式运行下列套件。核对假空页、延迟加载、折叠组点击次数、共用主页、已见时间丢失及失败时文件字节和修改时间。观测耗时，不按绝对秒数判定结果。业务测试不使用真实账号或真实写入。

```shell
uv run --offline --no-sync pytest tests/offline_due_pages.py -v
```

P3 起沿用原 Hatch 配置构建 wheel。以下命令检查资源字节，脚本执行另由页面测试验证。选用空的输出目录，下例要求目录里恰好有一个 wheel。`-I -S` 排除源码目录及已安装包对导入结果的干扰。

```shell
uv build --offline --wheel --out-dir dist/refactor-check
uv run --offline --no-sync python -I -S -c "
import sys
from pathlib import Path
from importlib.resources import files
wheel, = Path('dist/refactor-check').glob('*.whl')
sys.path.insert(0, str(wheel.resolve()))
js = files('bb_sync.blackboard') / 'js'
for name in ('todo_snapshot.js', 'announcement_entries.js'):
    data = (js / name).read_bytes()
    assert data.decode('utf-8').strip()
    assert data == Path('src/bb_sync/blackboard/js', name).read_bytes()
"
```

### 合入与回退

- 每个 PR 记录基线、改动范围、命令和结果。纯搬迁与行为修复分开提交。更新 [架构说明](architecture.md) 和测试地图，用户可见变化同步更新 [脚本契约](scripting.md)、配置说明或随包技能。
- 如出现清单误覆盖、手写内容或勾选丢失、重复写请求、冷启动引入重依赖、退出码或 JSON 意外变化，暂停依赖该批次的后续工作。保留能复现问题的最小离线样例。
- 只撤销对应的独立变更。若已有依赖，先逆序撤销依赖它的批次，再重跑失败用例和四项门禁。保留原门面到调用方迁移完成。代码回退无法撤回远端写入，结果不明时不得自动重试。
