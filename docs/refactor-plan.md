# bb-sync 代码重构计划书

本文档基于当前仓库代码评审结果编写，面向后续重构编码工作，旨在解决模块膨胀、跨层私有符号耦合、硬编码散落以及部分防御性冗余问题，同时严格守住项目既有行为契约与五条红线。

## 1. 重构目标与不可破坏的约束

### 1.1 核心目标

1. **消除跨层私有耦合**：让 `core/` 不再反向依赖 `blackboard/` 的 `_` 私有实现细节。
2. **拆解巨型模块与长函数**：将超过千行的混合模块按单一职责拆分为高内聚子模块，消除 100+ 行的多阶段巨型函数。
3. **收敛硬编码**：集中管理站点超时与等待策略，外置大段内联 JS，清理个人画像隐式默认值与残余死代码。
4. **保持对外契约稳定**：CLI 参数、退出码、stdout/stderr 分流、`--json` 输出结构、`due.md` 渲染格式与离线测试全部向后兼容。

### 1.2 五条红线（重构期间不得违反）

所有改动必须遵守 [AGENTS.md](../AGENTS.md) 与 [architecture.md](architecture.md) 中的约定：

1. **输出分流**：结果走 stdout、诊断走 stderr，统一经 `core.output.Console`；禁止 `print` 和打开 Rich markup。
2. **错误语义化**：可预期错误抛 `BbSyncError` 子类（`core/errors.py`），禁止裸 `sys.exit(1)`。
3. **冷启动**：`cli.py`、`context.py`、`commands/__init__.py` 顶层不得导入 `playwright`、`pydantic`、`rich` 等重量级依赖。
4. **配置**：`config set/unset` 必须走 `core/config_store.py` 行级编辑，保留注释与未知键。
5. **浏览器**：只驱动本机 Chrome / Edge（分离进程 + CDP `Browser.close` + 隔离 profile + 租约锁），不引入额外运行时。

---

## 2. 现状问题清单（基线）

| 问题类别 | 典型位置 | 现状说明 |
| --- | --- | --- |
| 巨型“上帝模块” | `src/bb_sync/blackboard/scraper.py`（2239 行 / 65 函数） | DOM 抓取、内联 JS 与自然语言日期/公告正则解析混杂 |
| 巨型“上帝模块” | `src/bb_sync/core/due.py`（1974 行 / 68 函数） | 多来源合并、旧 `due.md` 文本反解析、勾选保护与 Markdown 渲染混杂 |
| 编排函数过长 | `src/bb_sync/core/service.py`（1480 行） | `_scan_due_items`（207 行）、`run_sync`（115 行）等集中了过多分支与异常兜底 |
| 跨层私有导入 | `src/bb_sync/core/content_tasks.py` | 从 `blackboard.scraper` 导入 11 个 `_` 私有正则与函数；`scraper.py` 导入 `content._walk` |
| 超时与睡眠硬编码 | `sis/client.py`、`octe/client.py`、`blackboard/*.py` | 60+ 处散落的 `timeout=...` 与固定 `wait_for_timeout(...)`，无统一配置或倍率 |
| 内联大段 JS | `blackboard/scraper.py` | `scrape_due_items`（约 60 行 JS）与 `scrape_announcement_entries`（约 95 行 JS，含 HTML→Markdown 转换） |
| 隐式业务默认值 | `src/bb_sync/octe/survey.py` | `SurveyProfile` 默认硬编码 `SDS`、`Postgraduate`、`Male` 等特定个人背景 |
| 宽泛异常捕获 | `src/bb_sync/core/service.py` | 12 处 `except Exception as exc:`，可能掩盖非预期的内部编程错误 |
| 残余死代码 | `src/bb_sync/octe/client.py` | 存在未使用的空函数 `_unwrap(code: int) -> int` |
| 测试单文件过大 | `tests/test_units.py`（4516 行）、`tests/test_due_protection.py`（3141 行） | 用例与局部 fixture 混在少数大文件中，定位成本高 |

---

## 3. 分阶段重构路线图

重构按 **5 个独立 Phase** 推进，每个 Phase 均可单独评审、测试并合入，避免一次性大规模重写导致回归失控。

### Phase 1：清理死代码、统一超时策略与修复隐式默认值（低风险、高收益）

**目标**：在不改变模块结构的前提下，先消除明显硬编码与死代码。

1. **清理死代码**
   - 删除 `src/bb_sync/octe/client.py` 中未使用的 `_unwrap` 函数，并用静态检查确认无其他孤立私有函数。
2. **统一超时与等待常量**
   - 新增 `src/bb_sync/core/timeouts.py`（或挂在 `browser` / `core` 公共配置中），集中定义：
     - 页面导航超时（如 `NAV_SHORT_MS`、`NAV_DEFAULT_MS`、`NAV_SLOW_MS`）
     - 元素等待与交互超时（如 `ACTION_TIMEOUT_MS`、`SELECTOR_TIMEOUT_MS`）
     - 统一退避/轮询间隔，并提供环境变量或倍率系数（例如 `BB_SYNC_TIMEOUT_SCALE`）以便校园网/VPN 波动时调优。
   - 逐一替换 `sis/client.py`、`octe/client.py`、`blackboard/login.py`、`blackboard/submitter.py`、`blackboard/status.py`、`blackboard/scraper.py` 中的散落魔数。
   - 将 `sis/client.py` 中不必要的多处固定 `wait_for_timeout(300/500/800)` 优先改为基于 DOM 状态的条件等待（`wait_for_selector` / `wait_for_load_state` / locator 状态断言），仅在 PeopleSoft 帧异步渲染确实无可靠 DOM 信号时保留带命名常量的短等待并注明原因。
3. **消除 `octe/survey.py` 的个人背景隐式假设**
   - 审查 `SurveyProfile` 的默认字段（`school="SDS"`、`level="Postgraduate"`、`gender="Male"` 等）：
     - 在非 `--dry-run` 提交前，若用户未通过 CLI 参数或配置文件显式指定背景字段，应在诊断输出明确提示当前使用的背景值，或支持从 `config.yaml` 读取 `cte_profile`（保持向后兼容，不破坏已有 CLI 测试）。
4. **收紧 SIS VPN 路径常量**
   - 将 `sis/client.py` 中的 `VPN_HOME`、`SIS_HOME` 与 Cisco VPN 重写路径拆分为清晰的站点配置常量，并补充注释说明网关重写特征，避免散落多处重复定义（如 `SIS_HOMEPAGE = SIS_HOME` 合并）。

**Phase 1 验收门禁**：
- `uv run pytest`、`uv run ruff check .`、`uv run pyright` 全绿。
- 已有 CLI 行为与 `--json` 输出无任何变化。

---

### Phase 2：切断跨层私有耦合，抽离纯文本解析层（核心架构解耦）

**目标**：彻底解决 `core/content_tasks.py` 反向导入 `blackboard/scraper.py` 11 个私有符号的问题，为后续拆分 `scraper.py` 铺路。

1. **建立纯文本日期与分句解析模块**
   - 新增 `src/bb_sync/core/deadline_text.py`（纯 Python、零 Playwright 依赖），将目前散落在 `blackboard/scraper.py` 中与 DOM 无关的文本/正则解析能力迁出并公开命名：
     - 日期与时刻分句切分：`deadline_clauses`、`deadline_fragments`、`deadline_groups`、`deadline_stamps`、`find_dated_parts`、`month_number`
     - 公告/正文排除与变更前缀规则：`CHANGE_PREFIX_RE`、`CLOCK_LINE`、`DATE_CHANGE_RE`、`OPENING_RE`、`excluded_notice`
   - 同步梳理 `core/deadline_time.py` 与新模块的职责边界：`deadline_text.py` 负责从自然语言片段提取候选日期/分句，`deadline_time.py` 负责跨来源时间戳对齐、推断年份与冲突裁决。
2. **更新依赖方向**
   - `core/content_tasks.py` 改为只从 `core.deadline_text` 导入公开符号。
   - `blackboard/scraper.py` 改为调用 `core.deadline_text`（遵循 `blackboard -> core` 单向依赖或平级纯逻辑依赖，不再让 `core` 反向依赖 `blackboard._*`）。
3. **整理 `blackboard` 内部私有导出**
   - 将 `content.py` 的 `_walk`（被 `scraper.py` 导入）与 `models.py` 的 `_PORTAL_HOME` / `_PORTAL_COURSES` 改为模块级公开命名或显式 `__all__` 契约，避免跨文件导入下划线符号。

**Phase 2 验收门禁**：
- 全仓库检查 `from bb_sync.* import _...`（除 `__version__` 外）归零。
- `tests/test_content_tasks.py`、`tests/test_columns_and_deadlines.py`、`tests/test_deadline_time.py` 全绿。

---

### Phase 3：拆解 `blackboard/scraper.py` 并外置内联 JS

**目标**：将 2239 行的 `scraper.py` 拆分为职责单一、单文件 ≤500 行的若干模块。

1. **外置内联 JS 脚本**
   - 新建 `src/bb_sync/blackboard/js/` 目录（需在 `pyproject.toml` 打包配置中确认包含非 `.py` 资源文件）：
     - `todo_snapshot.js`（原 `scrape_due_items` 内联 JS）
     - `announcement_entries.js`（原 `scrape_announcement_entries` 内联 JS，含 `toMarkdown`）
   - 在 Python 侧通过 `importlib.resources`（或基于模块路径的缓存读取函数）加载 JS，保留 `list_snapshot` 包装能力。
   - 优点：JS 可独立进行语法检查（或通过 `node --check` 可选检查，不引入运行时依赖），Python 文件大幅瘦身。
2. **按职责拆分 `scraper.py`**
   - `src/bb_sync/blackboard/portal.py`：门户与课程列表抓取（`_course_links`、课程分组与 slug 生成）。
   - `src/bb_sync/blackboard/todos.py`：课程主页 To Do 模块抓取与折叠组展开（`scrape_due_items`、`_expand_due_group`、`_due_view_problem`）。
   - `src/bb_sync/blackboard/announcements.py`：全局公告抓取与公告待办/事件解析（`scrape_announcement_entries`、`parse_announcement_due_items`、`_append_announcement_item`）。
   - `src/bb_sync/blackboard/scraper.py`：保留为轻量门面（Facade）做重导出，确保外部调用方（`service.py`、测试 monkeypatch `service.scraper.*`）无需一次性全改，待稳定后再决定是否逐步迁移调用点。

**Phase 3 验收门禁**：
- wheel 构建后验证 `js/` 资源文件正确打入包内（`uv build` 检查）。
- 所有涉及 `scraper` monkeypatch 的 CLI 与单元测试全绿。

---

### Phase 4：拆解 `core/due.py` 与 `core/service.py`

**目标**：解决 `due.py`（1974 行）与 `service.py`（1480 行）内部职责过载、长函数难维护、异常捕获过宽的问题。

1. **拆分 `core/due.py` 为三个高内聚模块**
   - `src/bb_sync/core/due_merge.py`：纯数据结构合并逻辑（`merge_due_items`、`merge_grade_deadlines`、标题归一化与冲突统计）。
   - `src/bb_sync/core/due_markdown.py`：`due.md` 渲染器（`build_due_markdown`、分组排序、Markdown 转义与相对日期文案）。
   - `src/bb_sync/core/due_history.py`：旧 `due.md` 文本解析与勾选保护（`_pending_todos`、`_conflict_dates`、`_restore_checks`、`missing_announcements` 等）。
   - `src/bb_sync/core/due.py`：作为统一导出门面，保持现有 `from bb_sync.core import due` / `from bb_sync.core.due import ...` 完全兼容。
   - *后续演进预留*：在 `due_history.py` 独立后，未来可平滑评估是否引入可选的 `.due-state.json` 来替代部分脆弱的 Markdown 正则反解析。

2. **拆解 `core/service.py` 长函数并收窄异常边界**
   - 将 207 行的 `_scan_due_items` 拆解为清晰的单课程管道函数：
     - `_collect_course_sources(...)`：读取 To Do、公告与内容扫描结果
     - `_apply_columns_and_details(...)`：结合评分列计划回读原生作业详情
     - `_verify_and_record_coverage(...)`：执行丢失保护校验并构造 `DueCoverage`
   - 梳理 `service.py` 中的 12 处 `except Exception as exc:`：
     - 区分**可预期外部故障**（Playwright `PWError` / `PWTimeout`、`TransientReadError`、`NetworkError`、`ValueError` 等）与**内部程序异常**（`TypeError`、`AttributeError`、`KeyError` 等不再静默降级为“页面读取失败”，便于暴露真实 Bug）。
     - 保持 `is_target_closed(exc)` 优先向上传播的既有红线。

**Phase 4 验收门禁**：
- `tests/test_due_protection.py`、`tests/test_announcement_events.py`、`tests/test_cli_e2e.py` 全绿。
- `_scan_due_items` 拆解后每个子函数控制在 50 行以内，圈复杂度显著下降。

---

### Phase 5：整理测试结构（可选 / 持续改进）

**目标**：降低测试文件单文件阅读与维护成本，不减少覆盖率。

1. 将 `tests/test_units.py`（4516 行）按被测模块拆分为：
   - `tests/test_config.py`（`config` + `config_store`）
   - `tests/test_scraper_parsing.py`（分类关键词、slug、文本解析）
   - `tests/test_downloader.py`、`tests/test_errors_and_output.py` 等。
2. 将 `tests/test_due_protection.py`（3141 行）按保护维度拆分为作用域保护、勾选迁移保护与多来源缺失保护，共用测试夹具保留在 `tests/conftest.py`（避免跨测试文件互相导入 helper）。

---

## 4. 重构后的目标目录地图（核心部分）

```text
src/bb_sync/
├── core/
│   ├── timeouts.py          # [新增] 统一超时、轮询与退避策略常量
│   ├── deadline_text.py     # [新增] 纯文本日期/分句/公告排除正则提取（原在 scraper.py）
│   ├── deadline_time.py     # 跨来源日期/时刻对齐与冲突裁决
│   ├── content_tasks.py     # 仅依赖 core.deadline_text / deadline_time
│   ├── due.py               # 门面重导出（保持向后兼容）
│   ├── due_merge.py         # [新增] 多来源任务合并与评分日期匹配
│   ├── due_markdown.py      # [新增] due.md 渲染
│   ├── due_history.py       # [新增] 旧清单反解析与勾选/缺失保护
│   └── service.py           # 瘦身后的流程编排（子阶段函数化、窄化异常捕获）
└── blackboard/
    ├── js/                  # [新增] 外置浏览器端 JS 脚本
    │   ├── todo_snapshot.js
    │   └── announcement_entries.js
    ├── portal.py            # [新增] 门户课程列表与 slug
    ├── todos.py             # [新增] To Do 抓取与折叠组展开
    ├── announcements.py     # [新增] 全局公告抓取与解析
    └── scraper.py           # 门面重导出（保持 monkeypatch 兼容）
```

---

## 5. 编码与验证工作流

每完成一个 Phase（或其中的子步骤），必须在提交前运行完整离线门禁：

**zsh / bash（macOS / Linux）**：

```shell
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

**PowerShell（Windows）**：

```powershell
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

补充自查项：
- 确认冷启动测试（`tests/test_cli_e2e.py` 中对 `--version` / `--help` 顶层导入的防线）未被破坏。
- 若新增了 `js/` 等非 `.py` 资源文件，需执行打包检查确认 wheel 中包含这些资源文件，且不要修改与当前 Phase 无关的注释、docstring 或配置格式。
