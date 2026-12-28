# 更新日志

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [未发布]

暂无。

## [2.10.0] — 2026-12-29

### 新增

- **只读成绩查询与可选 `grades.md` 落盘**：新增 `bb-sync grades` 命令，复用已登录会话访问各课程的
  My Grades 页面，按课程输出评分项的名称、得分、满分、权重、类别、截止、状态、是否已公布以及页面
  `Total` / `Weighted Total` 总评；页面没有的字段保持占位而不臆造数值。命令默认只读且不写盘，`--write`
  才通过临时文件 + `os.replace` 原子更新课程目录下的 `grades.md`；支持 `--course` 过滤、
  `--include-retired` 与 `--include-stale`，把成绩抓取拆分到零 Playwright 依赖的 `grades_parsing` 与延迟
  导入的命令模块。
- **按配置权重估算加权分**：在 `config.yaml` 新增 `weights`（课程代码 → 类别 / 关键词 → 百分比），
  `grades` 会把 My Grades 条目按类别与内置别名归因到权重表，额外输出「按配置权重估算」的已评分权重、
  已获得权重与折算分，并明确标注为估算而非官方 Total；未配置权重的课程保持纯页面数据，不报错。
- **旧学期遗留行过滤**：状态为 `upcoming`、未公布、无分数且截止日期早于课程标题里本学期起点的行默认隐藏，
  并在文本输出提示隐藏数量；`--include-stale` 可临时显示并在文本与 JSON 中标注 `stale`。本学期正常
  upcoming 行、评分中项目、已评分的旧行以及缺少学期标记或截止日期无法解析的行都不受影响。
- **Total 一致性提示**：页面 `Total` / `Weighted Total` 与可见已评分项之和超出 0.5 分容差时，文本输出
  追加一句提示说明页面总评含学生端不可见项目、可见项合计仅供参照；JSON 增加稳定的
  `total_mismatch` / `total_check` 字段。被隐藏或标为 `stale` 的行不参与合计，一致或总评为 `-` 时不提示。

### 改进

- **`gh` 风格的非阻塞更新检查与升级提示**：更新检查改为标准库后台 daemon 线程异步刷新与 24 小时
  原子缓存（临时文件 + `os.replace`），缓存缺失或过期时以短超时查询 GitHub Releases，主命令结束
  最多短暂等待已完成结果或回退旧缓存，慢网络与断网不再拖慢退出。仅在命令成功结束且 `stderr` 为
  交互式 TTY 时输出 1–2 行 `当前版本 → 最新版本` 提示，按检测到的安装方式（`uv tool` / `pip` /
  `pipx` / 可编辑源码）给出可复制的升级命令与 Release 链接；`--json` / `--quiet` / `--help` /
  `--version` / shell 补全 / CI 环境变量与禁用开关（含 `BB_SYNC_NO_UPDATE_NOTIFIER`、
  `NO_UPDATE_NOTIFIER`）下完全静默且不发起检查，所有网络异常静默吞掉，不改变命令退出码。

### 文档

- 同步更新 README、`docs/commands.md`、`docs/config.md`、`docs/scripting.md`、`docs/architecture.md`、
  `docs/testing.md` 与 `skills/bb-sync/SKILL.md`，补充 `grades` 命令、`weights` 配置、更新检查约定与
  新增离线测试说明。

## [2.9.0] — 2026-12-29

### 新增

- **长期未更新课程退役提醒与独立 `retired` 配置**：新增 `bb-sync course retire` /
  `bb-sync course unretire` 命令（纯本地配置行级编辑，不启动浏览器），并在配置中新增
  `retired` 列表与 `stale_days`（默认 `30` 天）。已退役课程在 `run` / `due` / `status`
  中默认跳过（不删除本地文件），可通过 `--include-retired` 临时包含；`course list`
  以 `[retired]` 标注已退役课程；`run` 同步后会按课程活跃记录提示长期未更新课程并给出
  一键退役命令。

### 修复

- **大附件浏览器流式下载防卡死、进度显示与中断清理**：为浏览器 `fetch` 流式下载补充
  单分片读取超时与实时进度输出，读完后显式释放响应缓存避免长时间挂起或内存累积；
  收到中断取消信号时中止流式读取、自动清理陈旧 `.part` 分片，并在 Windows 文件锁场景下
  重试删除临时文件。
- **作业提交防重复点击与登录失效错误语义**：`submit` 提交按钮严格只点一次，点击触发后
  若未发生整页跳转（如 AJAX 提交或响应较慢）不再二次点击，避免重复提交；打开作业页被
  退回登录页时改为抛出 `AuthError`（退出码 `3`）而非通用 `BbSyncError`。
- **SIS 断线传播与配置环境变量解析修复**：`sis` 操作遇到浏览器中途关闭时向上传播
  `TargetClosedError`，不再被吞成普通错误；修复配置环境变量解析、控制台输出复用与
  CLI 多行帮助排版问题。

### 改进

- **核心模块与测试架构重构**：
  - 将 `sis` 拆分为 `session` / `search` / `cart` / `service` 模块并下沉命令编排；
  - 将 `octe` 改为延迟导入、下沉 `octe/service.py`、统一错误语义并补齐完整单测；
  - 拆分 `browser/leases.py`、新增共享 `open_page` 与 `browser/adfs.py` 辅助并统一接入各服务；
  - 拆分 `blackboard/announcements.py` 与 `blackboard/status_parsing.py`，解耦 `core` 与
    `blackboard` 状态依赖；
  - 将原 `tests/test_units.py` 按模块职责拆分为多个独立测试文件，离线测试总数扩展至 548 项。

### 文档

- **精简 README 并补齐命令与架构文档**：将 `README.md` 精简为快速着陆页，新增
  `docs/commands.md` 承接全部子命令详细用法，修正全仓文档与示例配置（`config.example.yaml`）
  漂移并补充双平台命令示例。

## [2.8.4] — 2026-12-28

### 修复

- **同名附件更新不再被跳过，同时保护本地修改**（#1）：在 `~/.bb-sync/downloads/`
  按课程目录与附件 URL 记录上次核验过的本地摘要及远端版本标识（`ETag` /
  `Last-Modified`）。远端未变且本地未改时仅发一次 `HEAD` 跳过；远端更新且本地未改时
  完整下载到 `.part` 校验后原子替换；本地已修改或缺少版本记录且内容不同时保留原文件，
  将远端版本另存为按 URL 摘要区分的独立文件并通过警告提示。
- **不同 URL 的同名附件不再互相覆盖**：同一目录下来源不同、内容不同的同名附件各自
  使用按 URL 摘要生成的稳定文件名并写入版本记录，后续增量同步持续复用各自路径。
- **拦截更多异常响应覆盖原文件的边界情况**：登录页检测综合实际响应 `Content-Type`、
  最终 URL、登录页特征与扩展名，避免登录页覆盖 `.csv` 等文本附件（正常 `.html` 课件
  不受影响）；兜底整块 `GET` 遇到 `206` 时校验 `Content-Range` 覆盖完整文件才接受；
  `HEAD` 与 `GET` 版本标识不一致时优先采信 `GET` 侧响应头，避免写入错误的已验证缓存。

## [2.8.3] — 2026-12-24

### 修复

- **共享浏览器多进程互相关停与标签页抢占**：会话在
  `BB_SYNC_HOME/.browser-profile/leases/` 登记分离的 `<session_id>.lock`（仅承载
  独占锁的占位字节）与 `<session_id>.json`（元数据），并用实例级短时控制锁
  `control.lock` 串行化陈旧租约清理、浏览器复用/重启决策与租约登记；退出时仅当
  无其他活跃租约且未 `--keep-open` 才关闭浏览器。需要切换显示模式/浏览器但仍有
  其他会话占用时拒绝重启（`EnvironmentError_`，退出码 7）。`connect()` 改为上下文
  管理器，每次创建独立标签页并在 `sync_playwright()` 退出前只关闭自有页面。
- **浏览器中途关闭不再被吞掉**：下载探测/通道、同步编排、待办扫描、状态采集、
  提交回执与表单辅助函数的容错边界遇到 Playwright `TargetClosedError` 一律向上
  传播；`do_login()` 不再把它包成 `AuthError`。`cli.py` 顶层按类名 + Playwright
  模块识别（不导入 Playwright，保持冷启动）并转换为 `EnvironmentError_`（退出码 7）
  与中文可操作提示，不再打印未预期错误堆栈与 issue 引导。

### 改进

- **`--keep-open` 只保留浏览器实例**：会话结束仍清理自己的租约（不保留活跃租约），
  后续命令在同模式下复用实例、模式不同时按无并发会话重启。
- **启动与增量同步性能优化**：`is_logged_in()` 从固定 2s 盲等改为 100ms 短轮询
  （2s 上限、URL 判据不变）；浏览器启动/关闭轮询从 250ms 降到 100ms；`keyring`
  延迟导入，已登录运行不再加载钥匙串依赖；`build_index()` 在遍历层剪枝
  `.git/.venv` 并保持原 `rglob` 顺序与索引结果；已有可信扩展名且非占位名的本地
  已存在条目在 `HEAD`/`Range` 前直接匹配本地索引/目标文件，省掉重复探测请求。

## [2.8.2] — 2026-12-22

### 改进

- **公告改为一次抓取、按课程分发**：`run` 与 `due` 先请求一次全局公告页
  （`method=search&context=mybb&viewChoice=3`），按每条公告的 `Posted to:` 匹配课程
  （优先规范化标题，交叉列出课程按课程代码兜底），再分发写入各课程
  `announcements.md` 并供待办提取使用；不再为每门课重复访问公告页。机构公告、未选
  课程与歧义命中会被忽略。

## [2.8.1] — 2026-12-20

### 修复

- **避免关键词命中单词内部子串**：英文归类关键词改为整词匹配（兼容复数与 `hw1` 这类
  紧跟数字的写法），`Syllabus.pdf` 不再因为包含 `lab` 被放进 `tutorials/`，
  `collaborate` 等词也不会误判；中文关键词仍按包含匹配。默认 assignments 增加
  `assessment` 与 `group project`，让 Blackboard 的 `Assessment Scheme` /
  `Group Project` 内容区文件归入 `assignments/`。
- **修正内容区递归把顶层菜单当成子文件夹**：每个内容页左侧都会出现全部顶层菜单链接，
  此前第一个内容区会提前递归其它顶层区并耗尽 `max_depth`，导致后面的子文件夹（如
  `Assignments and Exams / Homework Solutions`）漏抓或分类时丢失父级目录语义；
  现在排除顶层菜单链接，并把完整内容区路径带入归类。
- **作业 `hwN` 目录识别更准确**：`HW_NUM` 不再把 `dataset1` / `reset2` / `subset3`
  里的 `set` 当成题号；归入 `hwN/` 时改用探测后的真实文件名，避免页面显示名不含编号时
  `assignments/` 与明细路径不一致。
- **同名副本的落盘顺序与日志更稳定**：同一文件同时挂在 `assignments` / `tutorials` 与
  兜底 `lectures` 内容区时，优先按更具体的分类处理，不再受左侧菜单顺序影响；已有文件
  日志按实际所在目录显示，不再打印 `[lectures] assignments/...` 这类矛盾标签。

## [2.8.0] — 2026-12-17

### 新增

- **`bb-sync sis`：经学校 VPN 查询 SIS 课程与购物车**：使用系统钥匙串中的学号和密码
  登录 `vpn.cuhk.edu.cn`，经 ADFS 进入 `sis.cuhk.edu.cn`。`sis course` 按学期和 career
  查询教学班、教师、时间地点、容量、学分、Grading basis、简介、教材与选课限制；
  `sis cart` 读取 Shopping Cart，`sis add` / `sis remove` 按 Class Nbr 加入或移出购物车。
  `--term` 支持 `current`、`next` 或 `2026-27-2` 这类简写。`add` 只写购物车，不点最终的
  Enroll；`remove` 只影响购物车，不动已正式选上的课。SIS 的拒绝原因会原样作为
  `message` 返回，不当作成功。
- **`bb-sync submit --resubmit`：通过 Start New 追加提交**：已有提交记录时，显式加
  `--resubmit` 会在 Blackboard 回执页点击 `Start New`，确认进入新的 attempt 表单后再上传，
  旧 attempt 仍保留在提交历史中。默认仍只预览且拒绝重复提交；真正追加仍需 `--yes`，
  未提交过的作业则按首次提交流程处理。

### 修复

- **SIS 购物车操作不再被 VPN 占位页吞掉**：PeopleSoft 页面 `form.action` 里的 VPN 重写
  token 常常是过期的一份，直接点按钮会落到空白占位页。改为用当前帧 URL 提交同一份表单
  数据，能拿到正常响应。

### 改进

- **购物车被拒时给出可操作提示**：SIS 拒绝加入购物车时，除保留英文原文（`message`）外，
  新增 `hint` 说明购物车当前学期、该学期选课窗口（从 Enrollment Dates 实时读取）和下一步
  怎么做；命令以退出码 1 结束、stdout 保持为空，便于脚本判断。

## [2.7.1] — 2026-12-11

### 文档

- **agent skill 补充 OCTE 评教**：`bb-sync cte` 的用法、`--dry-run` 先行核对、
  背景题参数与「提交不可撤回」的边界写进随包分发的 `SKILL.md`，触发词加上
  评教 / CTE / OCTE。

## [2.7.0] — 2026-12-11

### 新增

- **`bb-sync cte`：一键完成 OCTE 评教**：复用 bb-sync 自己的浏览器 profile
  （OCTE 与 Blackboard 共用 ADFS SSO），把 `octe.cuhk.edu.cn` 待评教列表里的问卷
  逐门提交。满意度题（q1–q18）默认全选最高档 `6`，背景题（学院 / 层次 / 年级 /
  课程类型 / 性别 / 语言 / 投入时间 / 预期成绩）有内置默认值，可用同名参数覆盖；
  多教师的小班课会先取 SIS 教师名单再按人填。`--dry-run` 只预览作答，
  `--course` 可只跑指定课程。

## [2.6.0] — 2026-12-07

### 新增

- **`bb-sync status`：只读查询作业提交状态**：从课程 My Grades 读取作业清单、状态、
  最后活动与成绩，再按标题映射到内容区的提交页；已经提交过的作业会补上
  `Review Submission History` 里的回执时间和文件名。默认只列已提交 / 已评分 /
  评分中的项目，`--all` 才包含未提交项；支持 `--course` 过滤和 `--json` 输出。
  整条命令只做页面读取，不上传、不点击提交，也不修改任何站点内容。
- **随包分发的 agent skill**：wheel 内包含 `bb-sync` 技能，新增
  `bb-sync skill install` / `status` / `update`，默认安装到
  `~/.agents/skills/bb-sync`。manifest 记录内容哈希，能识别包升级后的
  `outdated`、被手改的 `modified` 和非 bb-sync 管理的目录；`--force` 才覆盖。
  因为 Python wheel 没有可靠的 post-install 钩子，实际落盘发生在首次运行普通
  `bb-sync` 命令时（自动安装）；升级后普通命令会自动更新已安装且未被手改的技能，
  也可手动运行 `skill install` / `skill update`。`skill` 子命令本身不会触发自动
  安装或更新，方便先用 `skill status` 检查。

## [2.5.0] — 2026-12-06

### 新增

- **`bb-sync submit`：代提交作业**：复用 `run` 已经建好的浏览器登录态（同一个
  profile、同一套 ADFS 登录），把本地文件上传到 Blackboard 作业提交页。
  `--url` 可直接粘贴作业页地址（自动解析 `course_id` / `content_id`），也可以用
  `--course` + `--content`；`--file` 可重复以挂多个附件。
  提交不可逆，所以默认**只打印提交计划**，必须显式加 `--yes` 才会点站点上的提交按钮；
  提交后以页面回执为准，等不到回执会报错提示到页面确认，不会把「点击成功」当成
  「提交成功」。

## [2.4.0] — 2026-12-02

### 修复

- **同步不再整份覆写 `due.md`**：此前每次同步都会按 Blackboard 数据重新生成整份文件，
  用户手写的 CEC 论文、Final Project、Peer Evaluation 等章节会被直接抹掉。现在生成区
  用 `<!-- bb-sync:begin -->` / `<!-- bb-sync:end -->` 标记，同步只替换标记之间的内容，
  标记之外的手动待办、笔记和完成记录原样保留；旧版无标记文件首次迁移时也会剔除生成行、
  保留手写章节，不再复制旧内容。
- **手写的完成记录能认回本次待办**：`[x]` 不再只认标准生成行的精确签名，还会从手写行
  提取「课程 + 标题」，按课程代码、作业 / 考试编号或主题词匹配。`DDA5002 Homework 5`
  和 `MDS5110 Assignment 3` 这类已在手写区标记完成的条目，不会因为 Blackboard 仍返回
  To Do 就重新变成未完成；作业与测验 / 考试的编号不会互相误认。
- **考场调整公告不再被误判成考试**：公告正文里的「preparations for the CET-4 and CET-6
  exams」只是背景说明，此前会被当成一场考试并生成待办。现在会跳过
  「preparations for / CET-4 / CET-6 / conflict with / because of」等语境里的关键词；
  正文明确写考试日期的公告仍然正常收录。

### 变更

- `due.md` 生成区新增 HTML 注释标记；标记之外的文本由用户维护，同步不会改动。

## [2.3.0] — 2026-11-04

### 修复

- **公告里没有编号的作业名也能认出**：此前作业名规则要求 `HW4` / `Assignment 2`
  这类带编号写法，CSC5010 的 `Homework on Probabilistic Reasoning`（截止
  2026-11-15）整条被静默丢弃。现在接受「作业词 + 可选编号 + on / about 主题」的
  写法，守卫改为「标题或截止行相邻行含作业词」；`Week 4 Materials Uploaded` 这类
  没有作业语境的日期仍然不收录。
- **To Do 与公告叫法不一致时不再静默丢弃**：Blackboard 把 HW4 的作业容器命名成
  `Assignment 5`，与同一天公告的 `Homework assignment 4` 冲突，旧版按「To Do 优先」
  直接丢弃公告条目。现在保留 To Do 的日期与类型，把公告标题记为该条目的别名，
  `due.md` 渲染成 `Assignment 5（公告称 Homework assignment 4）`，文件头部解释括号含义。
- **同一编号的两种写法不再重复成两条**：`HW4` 与 `Homework assignment 4` 的主题词
  集合没有交集，旧版判不成同一件事，同一天会列两条；现在补充「同为作业类说法且
  编号相同」的判定。
- **分歧提示补全到待办明细**：`bb-sync due` 与 `bb-sync run` 的汇总会打印
  「发现 N 处来源分歧」，`run` 的明细行与 `due.md` 共用同一套标题渲染，直接显示
  `Assignment 5（公告称 Homework assignment 4）`，不必再回 `due.md` 对照。

### 变更

- `due.md` 行格式：带来源分歧的条目会在标题后追加 `（公告称 …）`，文件头部相应多一行说明。
- `--json` 的 `items` 元素新增 `aliases` 字段（无分歧时为空数组）。

## [2.2.1] — 2026-11-02

### 修复

- **`doctor` 网络检查不再建议连接学校 VPN**：`bb.cuhk.edu.cn` 校外可以直接访问，
  原提示「校外使用需要先连接学校 VPN」会把网络问题误导向 VPN，连上后仍失败反而
  更难判断。现在改为提示检查本机网络，说明系统代理无法转发 HTTPS 时先关代理重试，
  并给出 `bb-sync doctor --skip-network` 作为跳过检查的方式；README 排障条目同步更新。

## [2.2.0] — 2026-10-31

### 修复

- **公告里的考试日期跨行也能读到**：此前只取关键词同段内的日期，遇到
  `Midterm Exam Information` 换行、空行后才写 `Date: November 1` 的公告会整条漏掉
  （DDA5002、MDS5020 的期中就是这样漏报的）。现在在关键词之后 240 字符内查找，
  允许跨段，仍只取关键词之后的日期。
- **公告里的作业 deadline 计入待办**：新增 `assignment` 类型，逐行识别「日期 +
  due / deadline / submit / 截止 / 提交」的截止行，并要求能认出 `HW4` /
  `Assignment 2` 这类作业名；没名字的日期不收录。公告推断的作业逾期仍留在
  「已逾期」（可能还没交），不像考完的考试那样归档。
- **To Do 与公告条目去重**：同一课程、同一天、标题指向同一件事时保留 To Do 模块
  那份，公告推断的重复条目丢弃（如 MDS5020 的 Coding Assignment 2）。
- **`due.md` 内容没变时不再重写**：比较时忽略「更新时间」行，避免每次运行都产生
  只有时间戳的 diff；终端会提示「内容未变，未重写」。

### 新增

- **`due.md` 支持勾选完成**：每条待办渲染为 GFM 任务列表 `- [ ]`，手动改成
  `- [x]` 后下次同步按「日期 + 课程 + 标题」认回同一条并保留完成状态——签名不含
  「还有 N 天」这类每天变化的相对时间，跨天同步也不会丢。

## [2.1.1] — 2026-10-31

### 变更

- `run` / `due` 不再逐课程打印「待办 xN，公告测验/考试 xM」：这几行与末尾的
  「待办明细」定位重复，只有计数、看不到内容。待办结果统一在「待办明细」与
  `due.md` 中呈现；抓取失败仍会即时告警。

## [2.1.0] — 2026-10-31

### 新增

- `bb-sync run` 在「汇总」之后新增「新下载明细」，逐行列出本轮真正新落盘的文件
  及其课程（相对课程目录的路径，作业带 `hwN/`），例如
  `[new] CSC5010 | assignments/hw2/report.pdf`；没有新文件时不打印。`--json run`
  同步增加 `files` 数组（`course` / `category` / `name` / `path`，其中 `path` 为
  绝对路径），脚本可以直接取用。
- 诊断输出改用语义色板：章节标题加粗、课程代码与 `[due]` / `[new]` 前缀青色、
  新下载绿色、dry-run 与待办黄色、逾期红色、测验 / 考试徽标紫色、关键数字加粗，
  正文从淡灰色恢复为终端默认前景色。颜色只在 `core/output.py` 定义一处；新增
  `Console.line((文本, 样式), ...)` 按片段上色，不启用 Rich markup——诊断里的
  方括号文本（`[new]`、`[作业]`）不会被误判成标签。
- 着色随终端能力自动开关：输出被重定向、终端不支持颜色、设置 `NO_COLOR`
  （任意非空值）或 `--json` 时都不输出转义序列，stdout 的 JSON 保持纯净。

## [2.0.0] — 2026-10-14

### 变更（破坏性）

- **移除 Steel 浏览器后端，改用本机已装的 Chrome / Edge**（没有 Chrome 时自动回退
  Edge），通过 CDP 驱动。不再需要 Node.js / npm，首次运行也不再从 GitHub 下载
  约 90 MB 源码再跑 `npm install`——此前首次准备要几分钟、安装目录约 700 MB，
  现在这些全部省掉，且不再依赖 github.com 可达。
- 浏览器以**分离进程**运行——独立于 CLI 存活，命令跑到一半关掉终端也不会被带走——
  但**跑完会自动关闭**，成功或失败都不留后台进程。保留状态下的冷启动 0.3 秒、
  复用 0.01 秒（本机实测）。
- **登录态位置变更**：profile 改存 `~/.bb-sync/.browser-profile/<chrome|edge>`，
  登录态仍跨次运行保留；旧目录 `steel-chrome` 不再使用，升级后需要重新登录一次。
- `bb-sync doctor` 去掉 Node.js / npm 两项（现在只依赖浏览器），网络项改为探测
  Blackboard 站点本身——原来探 github.com 只是为了下载 Steel。
- 旧版 `~/.bb-sync/.steel` 目录如仍存在，`bb-sync doctor` 会提示手动删除以释放空间。

### 新增

- `--keep-open`（`run` / `due` / `course list`）：跑完保留后台浏览器，供手动过 MFA、
  连续多次运行或调试；配套 `bb-sync browser status` 查看状态、`bb-sync browser stop`
  关闭（登录态保留在 profile，下次同步会自动重启）。
- 抹掉 `navigator.webdriver`：浏览器一旦开启远程调试端口，这个值就是 true，
  站点常据此判定「被自动化控制」；现在通过 init script 处理，与旧后端的反检测
  能力保持对齐。

### 测试

- 删除 Steel 部署 / 回滚 / 锚点相关用例，新增浏览器探测、启动参数、端口文件解析、
  实例复用与显示模式切换、CDP 关闭等用例；`doctor` 的检查项回归防线同步更新。

## [1.10.0] — 2026-10-14

### 新增

- `--help` / `-h` 与无参数帮助支持彩色输出：章节标题与 `Usage:` 加粗，
  选项名、命令名用青色。颜色只在输出到终端时出现——管道或重定向时 Click 会
  自动剥掉 ANSI，脚本里 grep 帮助内容不受影响。
- `-h, --help` 与 `--version` 的说明文案本地化为中文。此前是 Click 硬编码的
  `Show this message and exit.` / `Show the version and exit.`，与其余中文
  说明不一致。

### 变更

- 子命令帮助不再走 Typer 自带的 Rich 面板，统一改用 Click 的 formatter。
  那套面板在终端里其实并不上色，而且 Rich 会二次处理彩色转义序列（`\x1b`
  被吃掉、只剩字面量 `[1m`）。换掉之后 `bb-sync --help` 不再导入 rich，
  帮助路径也随之变快。

### 测试

- 新增彩色帮助的回归用例：管道下必须无 ANSI；伪终端下必须有 ANSI，且剥离
  转义后与管道版本逐字一致（守住列对齐没被样式破坏）；`--help` 不得导入 rich；
  `-h, --help` 的说明须为中文。

## [1.9.0] — 2026-10-14

### 变更

- **仓库更名为 `cuhk-shenzhen-blackboard-sync`**（原 `bb-sync`），让校内同学更容易搜到。
  GitHub 会自动重定向旧地址，已安装的用户不受影响；但 `bb-sync` 提示里的
  更新 / 反馈链接、`pyproject.toml` 里的项目地址都已指向新仓库。
- **发布到 PyPI**：安装方式简化为 `uv tool install bb-sync`，不必再记 GitHub 地址。
  发布走 Trusted Publishing，仓库里不保存任何 PyPI 密钥。

### 文档

- README 重写首页：补齐校名的各种写法（港中深 / 香港中文大学（深圳）/ CUHK-Shenzhen /
  CUHKSZ），新增徽章、`due.md` 与下载目录示例、文档导航，并补全了此前遗漏的
  `auth` / `config` 子命令。
- 免责声明补充说明：命令结束后会请求一次 GitHub Releases API 检查更新，
  只发送 `bb-sync/<版本号>` 作为 User-Agent，可用 `BB_SYNC_NO_UPDATE_CHECK=1` 关闭。

## [1.8.1] — 2026-10-14

### 修复

- 公告里的测验 / 考试考完之后不再占待办位：`due.md` 新增「已过期事件」分组排在最后，
  只供回看，既不挤进「已逾期」也不计进汇总行的「测验 N 项 / 考试 N 项」。此前公告类
  待办只与「公告发布时间」比较，日期一过仍按待办列出。
- 公告事件过期超过 7 天后不再收录（`_PAST_EVENT_RETENTION_DAYS`）：公告页会列出整
  学期的公告，没有保留期的话考完的测验会一直堆在 `due.md` 里。
- 终端待办明细改为「日期（状态）| 课程 | 标题」，并在明细前打印「待办明细」分区标题：
  已逾期的 To Do 标「逾期 N 天」，考完的测验 / 考试标「已过 N 天」。此前一屏只有日期，
  看不出哪几条已经过期。

### 测试

- 新增公告事件保留期与「已过期事件」分组的用例；公告解析测试显式传入 `today`，
  不再依赖运行当天的真实日期。

## [1.8.0] — 2026-10-13

### 新增

- `due.md` 除了课堂测验，也会从公告里整理带日期的**考试**，标记为【考试】并计入同一套
  优先级分组。考试关键词取 exam 系词（含 examination）与中文「考试」，外加 midterm /
  final 与 test 的组合（Final Test、Midterm Make-up Test）；单独出现的 midterm / final /
  test 不算，避免把「final report」「test your code」这类日常措辞误当成考试。一条公告
  同时提到考试和测验时归为考试（「Final Exam 覆盖 Quiz 1-3 内容」不该算测验）。
- `bb-sync --json due` 的 `items[].kind` 取值扩展为 `task` / `quiz` / `exam`。

### 测试

- 新增考试提取测试：英文与中文考试公告、midterm + test 组合、日常措辞的排除，
  以及考试优先于测验的归类。

## [1.7.0] — 2026-10-02

### 新增

- `due.md` 会从每门课公告里整理带日期的课堂测验（quiz），标记为【测验】并计入同一套
  优先级分组；`bb-sync due` 与 `bb-sync run` 均生效。读不出日期或日期早于公告发布时间
  的公告会被跳过，避免把复习资料里的 quiz 提及误当成待办。
- `bb-sync --json due` 的 `items` 新增 `kind` 字段（`task` / `quiz`），统计新增
  `announcement_failed`；公告抓取失败不影响 To Do 待办，单独提示。

### 改进

- 类型检查门禁从 pyright `basic` 提升到 `standard`（当前代码库零报错）：覆盖更多潜在
  类型问题，且与 VS Code + Pylance 读取同一份 `[tool.pyright]` 配置，编辑器与 CI 保持一致。

### 测试

- 新增公告测验提取测试：常见日期格式（`Oct.13`、`13 November 2026`、中文日期等）、
  月份拼写错误（`Octorber`）、跨年推断、历史公告与资料类提及的排除、Markdown 标记
  与来源失败统计。

## [1.6.1] — 2026-10-01

### 修复

- 登录态判定改为「有没有被踢回登录 / ADFS 页」，不再依赖门户首页文案（其正文由 JS
  异步渲染，登录态有效时会误判为未登录）；点「登录」后若已直接回到 BB 门户，则跳过 ADFS 表单。
- 登录流程中任一步超时/异常不再逃逸成「未预期错误 + 堆栈」：统一转为退出码 3 的
  `AuthError`，错误信息带上当前 URL，并保存现场截图与 HTML（`debug_login.png` /
  `debug_login.html`）。
- 登录失败与未预期错误的提示统一引导到 GitHub Issues（附 `debug_login.html` 等现场）。

### 改进

- 下载改用**浏览器原生通道**：先用 `HEAD` 廉价探测文件名/大小做增量去重，命中已存在时
  **不再下载文件体**；需要新下载时由 Chrome 直接流式写盘（不再整块读入内存）。浏览器
  下载在单轮内首次失败后熔断，回退整块读取兜底。
- 移除 v1.6.0 引入的 urllib 直连通道，下载与登录共用同一套浏览器网络栈，避免
  「浏览器能下、脚本直连被 TLS/代理拒绝」这类不一致，也不再刷「下载重试」日志。

### 测试

- 新增浏览器原生下载的离线测试：命中已存在不下载体、原子落盘、熔断回退、dry-run、
  Range 嗅探扩展名与大小校验。
- 新增「登录超时 / 意外异常都转成 `AuthError` 并落现场」「已登录却回到门户不再误跑
  登录流程」「URL 判定登录态」的离线测试。

## [1.6.0] — 2026-10-01

### 改进

- 下载改为流式 + 原子落盘：大文件不再整块读入内存；中断/失败只留下 `*.part`，
  下次运行用 `Range` 续传，不再出现「半截文件被当成已存在而永久跳过」。
- `--dry-run` 只读取文件头即可判定文件名与去重，不再完整下载每个文件。
- 同一轮同步中新落盘的文件会即时写入去重索引，避免不同名同内容的大文件重复下载。
- 下载连接失败会按退避自动重试；流式通道不可用时回退到浏览器请求上下文。
- 抓取页面的固定盲等改为「等关键元素 + 网络空闲」，等待上限仍为原固定时长：
  内容就绪的页面更早继续，空列表 / 慢页面不会更慢。

### 持续集成

- CI 质量任务扩展到 Windows，与 Ubuntu、macOS 一起运行 Ruff、Pyright 和全部离线测试。

### 测试

- 新增流式下载、原子落盘、dry-run、断点续传、重试、浏览器兜底与索引更新的离线测试。
- 新增等待策略的等待上限与「选择器缺失不重复等待」边界测试。

## [1.5.0] — 2026-09-28

### 新增

- 正式支持 macOS（Intel / Apple Silicon）。安装与使用文档同时覆盖 Windows PowerShell
  和 macOS zsh / bash；凭据在 macOS 上使用系统钥匙串保存。
- CI 质量任务扩展到 macOS，与 Ubuntu 一起运行 Ruff、Pyright 和全部离线测试。

### 改进

- Steel 后端在 macOS 上可从 Homebrew 的 `/opt/homebrew/bin` 或 `/usr/local/bin`
  定位 Node/npm，并同时探测系统与用户 `Applications` 下的 Chrome / Edge。
- macOS 启动 Steel 时使用独立进程会话，关闭终端不会再把后台服务一并结束。
- 下载目录位于未挂载的 `/Volumes/<名称>` 时立即给出配置错误，不再尝试在
  `/Volumes` 下创建同名普通目录。
- `bb-sync doctor` 的 git、Node.js 和浏览器修复提示会按 Windows / macOS 分别给出。
- macOS 的 `bb-sync config edit` 在未设置 `EDITOR` 时使用系统默认文本编辑器。

### 测试

- 新增 macOS 路径探测、npm 同目录解析、后台进程脱离终端、doctor 平台提示和
  配置编辑器契约测试。

## [1.4.0] — 2026-09-28

### 改进

- `bb-sync run` 在汇总后逐行打印待办明细（日期、课程、任务名）；没有待办时打印
  `Congratulations!`，`--json` 模式下这些诊断仍只写入 stderr。

### 修复

- 修正课程公告同步误把 `announcementInfo` 元数据当成公告正文的问题；改为读取
  `#announcementList` 中每条的标题、发布时间、正文和发布人，避免公告都写成
  `(无标题)` 或丢失正文；正文中的链接、图片、加粗和列表也会保留为 Markdown。

## [1.3.0] — 2026-09-28

### 改进

- `bb-sync run` 在同步课程资源后，复用同一浏览器会话扫描 Due / To Do 并更新
  `<root>/due.md`；`--dry-run` 只统计待办，不写文件。
- 完整扫描后没有待办时，`due.md` 写入 `Congratulations! 🎉`；若部分课程抓取失败，
  则明确提示结果可能不完整，避免误报全部完成。

## [1.2.0] — 2026-09-28

### 新增

- 新增 `bb-sync due`：扫描每门课程主页的 Due / To Do 模块，把全部待办整理到
  `<root>/due.md`，按已逾期、今天、明天、未来 7 天、之后和日期未知排列。
- `bb-sync --json due` 输出文件路径、课程列表以及包含 ISO 截止日期的待办明细，
  方便脚本进一步排序或提醒。

### 测试

- 新增 Due 日期解析、条目规范化去重、Markdown 优先级排序和 CLI JSON 契约测试。

## [1.1.0] — 2026-09-28

### 新增

- 普通命令成功后会检查 GitHub Releases（最多每天一次），发现新版本时在 stderr
  提示执行 `uv tool upgrade bb-sync`；检查失败静默跳过，不影响命令结果，也不会
  污染 `--json` 的 stdout。
- `bb-sync config set/unset root` 默认同步更新用户级配置，避免当前目录有项目配置时，
  换目录运行仍使用旧下载目录；相对路径会转为绝对路径，可用 `--no-sync-home`
  只修改当前生效文件。

### 文档

- README 精简为面向学生的安装与使用路径；开发约定移入 `AGENTS.md` 和
  `CONTRIBUTING.md`。

### 测试

- 新增自动更新检查、缓存、禁用开关、stdout/stderr 分流，以及下载目录同步与
  `--no-sync-home` 的测试。

## [1.0.2] — 2026-09-28

### 改进

- Steel 后端源码锚定到验证过的快照（`dacea7e2`，即上游 v0.5.4-beta 之后的
  4 个修复），不再跟随上游 `main` 分支漂移；以后升级只改代码里的锚点。
- 更新 Steel 时改为「先下载、成功后再替换」：中途失败自动回滚旧版本，不会再
  出现先把能用的安装删掉、结果装不回来的情况。
- `bb-sync doctor` 在已部署时显示 Steel 快照的短版本号（无元数据的老安装维持
  原提示）。

### 修复

- 半装状态（源码在、`tsx` 依赖缺失）不再被判定为「已部署」，避免启动报错后每次
  重试都不触发重装。

### 测试

- 新增 Steel 锚点、解压目录探测、平滑更新与失败回滚等单元测试；测试套件增至
  112 例。

## [1.0.1] — 2026-09-28

### 修复

- 同步启动前检查下载根目录所在磁盘或网络共享是否可用。配置指向不存在的盘符
  （如 `D:/courses`）时，CLI 现在返回退出码 4 和明确的修复提示，不再抛出创建
  `D:\` 盘根时的 `WinError 3` 堆栈。

### 测试

- 新增下载根目录创建与磁盘不可用的单元测试；测试套件增至 103 例。

---

## [1.0.0] — 2026-09-28

首个正式版。架构定型、CLI 契约稳定、测试与 CI 就位。

### ⚠️ 破坏性变更

- **包结构重组**：顶层模块 `sync.py` / `steel_backend.py` / `paths.py` / `creds.py`
  全部移入 `bb_sync` 包（src 布局），控制台入口由 `sync:main` 改为 `bb_sync.cli:main`。
  已按 README 用 `uv tool install` 安装的用户，`uv tool upgrade bb-sync` 即可，
  **配置文件与已下载的课程数据位置不变，无需迁移**。
- **参数形态子命令化**：旧版挂在顶层的 `bb-sync --headed` / `--dry-run` / `--doctor`
  分别迁移为 `bb-sync run --headed`、`bb-sync run --dry-run`、`bb-sync doctor`。
- **不再支持 `.env`**：凭据一律只存系统钥匙串，明文 `.env` 兜底已移除。

### 新增

- **`--json` 全局开关**：结果以单个 JSON 文档输出到 stdout，日志走 stderr，
  可直接接管道（如 `bb-sync --json course list | jq '.[].code'`）。
  注意 `--json` 须置于子命令之前。
- **语义化退出码**（0–8）：成功 0、未分类错误 1、用法错误 2、登录失败 3、
  配置问题 4、网络失败 5、目标不存在 6、环境缺失 7、用户中断 8，
  便于在 CI / 脚本中分支处理。
- **`course list`**：列出账号下可同步的课程，不下载任何文件。
- **`auth` 命令族**：`login` / `logout` / `status`，凭据管理独立成组。
- **同步计划预览**：开始下载前打印每门课程的落盘绝对路径，便于确认写入位置。
- **`docs/scripting.md`**：脚本/CI 集成的完整说明（输出通道、JSON 结构、退出码表）。
- **测试套件**：101 例 pytest（单元 + CLI 端到端），全离线、约 1.4 秒，
  由 CI 在每次 push / PR 时自动运行。

### 变更

- **架构分层**：CLI → Command → Service → Domain → Browser，各层职责单一；
  全局选项经统一的 `Context` 传递。
- **配置体系**：Pydantic 模型校验 + 四层优先级
  （CLI 参数 > `BB_SYNC_*` 环境变量 > 配置文件 > 内置默认值）。
- **冷启动优化**：`--version` / `--help` 只加载 typer/click，
  playwright、pydantic、rich、keyring 延迟到真正使用时才导入。
- **构建后端**：setuptools（`py-modules`）→ hatchling（`src/bb_sync`）。
- **`config set` 行级写入**：修改值时保留用户手写的注释与排版。
- 调试脚本统一移入 `scripts/`。

### 修复

- 修正一处导入期路径快照：`BB_SYNC_HOME` 曾被多个模块在导入时拷贝，
  导致运行期改写在部分代码路径上失效。
- CI 冒烟测试：`doctor` 输出走 stderr，改用 `2>&1` 落盘供断言。

---

## [0.7.0] — 2026-09-27

- 新增 `bb-sync doctor` 环境体检（git / Node / npm / 浏览器 / 网络 / 凭据 / 后端）。
- CI 增加 install-smoke 冒烟任务（干净容器验证安装），并支持并发取消。

## [0.6.0] — 2026-09-27

- 浏览器内核自动回退：Chrome 优先，Edge 兜底（适配仅预装 Edge 的裸机）。

## [0.5.0] — 2026-09-27

- 课程文件夹命名改用完整关键词，不再只取首词。
- Windows 下抑制后端控制台闪窗（`CREATE_NO_WINDOW`）。
- 首次运行自动生成默认配置。

## [0.4.x] — 2026-09-27

- 新增 `--root` 下载目录参数与首次运行提示，无凭据时交互录入。
- 首次运行自动部署 Steel 后端。
- 凭据改存系统钥匙串（keyring），不再落明文。

## [0.3.0] 及更早

- 支持安装为 CLI（`uv tool install`），用户级配置目录 `~/.bb-sync/`。
- 项目初始版本：Blackboard 课程资源自动同步。

---

[1.5.0]: https://github.com/asdukw/bb-sync/releases/tag/v1.5.0
[1.4.0]: https://github.com/asdukw/bb-sync/releases/tag/v1.4.0
[1.3.0]: https://github.com/asdukw/bb-sync/releases/tag/v1.3.0
[1.2.0]: https://github.com/asdukw/bb-sync/releases/tag/v1.2.0
[1.1.0]: https://github.com/asdukw/bb-sync/releases/tag/v1.1.0
[1.0.2]: https://github.com/asdukw/bb-sync/releases/tag/v1.0.2
[1.0.1]: https://github.com/asdukw/bb-sync/releases/tag/v1.0.1
[1.0.0]: https://github.com/asdukw/bb-sync/releases/tag/v1.0.0
[0.7.0]: https://github.com/asdukw/bb-sync/releases/tag/v0.7.0
[0.6.0]: https://github.com/asdukw/bb-sync/releases/tag/v0.6.0
[0.5.0]: https://github.com/asdukw/bb-sync/releases/tag/v0.5.0
[0.4.x]: https://github.com/asdukw/bb-sync/releases/tag/v0.4.1
