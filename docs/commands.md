# bb-sync 命令使用指南

本文覆盖 `bb-sync` 全部日常命令的用法、输出目录结构与操作边界，锚定源码位于 `src/bb_sync/commands/`。配置项说明见 [config.md](config.md)，`--json` 输出结构与退出码见 [scripting.md](scripting.md)，架构与内部机制见 [architecture.md](architecture.md)。

## 通用选项

以下选项在多条命令中通用：

| 选项 | 位置 | 适用范围 | 作用 |
| --- | --- | --- | --- |
| `--json` | 全局（子命令之前） | 全部命令 | 结果以单个 JSON 文档输出到 stdout |
| `--quiet` / `-q` | 全局（子命令之前） | 全部命令 | 抑制 stderr 普通日志并跳过自动更新检查 |
| `--verbose` / `-v` | 全局（子命令之前） | 全部命令 | 在 stderr 输出调试日志 |
| `--config <路径>` | 全局（子命令之前） | 全部命令 | 指定配置文件路径 |
| `--headed` | 子命令之后 | `run`、`due`、`status`、`grades`、`submit`、`sis *`、`cte` | 显示浏览器窗口，用于首次登录、MFA 或观察页面 |
| `--keep-open` | 子命令之后 | `run`、`due`、`course list`、`status`、`grades`、`submit`、`sis *`、`cte` | 命令结束后保留后台浏览器实例，供连续命令复用 |

## 同步课程与待办

源码位置：`src/bb_sync/commands/run.py`、`src/bb_sync/commands/due.py`、`src/bb_sync/commands/course.py`。

### 同步课程资料（run）

`bb-sync run` 增量同步课程附件与公告，并更新 `<root>/due.md`。下载器按课程目录与附件 URL 记录远端 `ETag` / `Last-Modified` 及本地 SHA-256 摘要：远端未更新的跳过，远端替换同名附件且本地未修改时原子替换，本地已修改或无记录且内容不同时保留原文件并将远端版本按 URL 摘要另存提醒。

Windows PowerShell：

```powershell
bb-sync run
bb-sync run --course CSC5010 --course DDA5002
bb-sync run --include-retired
bb-sync run --dry-run
bb-sync run --root "D:/University/courses"
bb-sync run --headed --keep-open
```

macOS zsh / bash：

```bash
bb-sync run
bb-sync run --course CSC5010 --course DDA5002
bb-sync run --include-retired
bb-sync run --dry-run
bb-sync run --root ~/University/courses
bb-sync run --headed --keep-open
```

下载目录默认位于 `~/courses`（Windows 为 `C:\Users\<用户名>\courses`，macOS 为 `/Users/<用户名>/courses`），结构如下：

```text
~/courses/
├── CSC5010_人工智能/
│   ├── lectures/
│   │   ├── 01 绪论.pdf
│   │   └── 02 搜索算法.pdf
│   ├── assignments/
│   │   └── hw1/
│   │       ├── hw1.pdf
│   │       └── starter.zip
│   ├── tutorials/
│   │   └── tutorial01.ipynb
│   └── announcements.md
├── MAT1001_微积分/
│   └── ...
└── due.md
```

有公告的课程会生成 `announcements.md`；没有公告的课程不生成该文件。修改默认下载目录或课程文件夹命名见 [config.md](config.md)。

### 生成待办清单（due）与课程管理（course）

`bb-sync due` 仅扫描课程主页的 Due / To Do 模块与课程公告，更新 `<root>/due.md`，不下载课件也不写入 `announcements.md`。`bb-sync course list` 列出账号下全部课程的代码、标题、本地目录名与退役状态（已退役课程标记为 `[retired]`）。

对于已结课的往期课程，可用 `bb-sync course retire` 将其加入配置文件的 `retired` 列表：默认在 `run`、`due`、`status`、`grades` 中跳过（不删除本地已下载文件）；需要临时包含时加 `--include-retired`，或用 `bb-sync course unretire` 恢复。当一门未退役课程连续达到 `stale_days`（默认 30 天）无更新且当前没有尚未到期的未来 deadline 时，`bb-sync run` 会在末尾向 stderr 输出低打扰退役建议。

```shell
bb-sync due
bb-sync due --course CSC5010
bb-sync due --include-retired
bb-sync due --root ~/University/courses
bb-sync course list
bb-sync course retire CSC1001 MAT1001
bb-sync course unretire CSC1001
```

`due.md` 按「已逾期、今天、明天、未来 7 天、之后、日期未知、已过期事件」分组排列，包含公告中带日期的课堂测验（`【测验】`）、考试（`【考试】`）与作业截止时间（`【作业】`）。考完的测验与考试归入「已过期事件」并保留 7 天。

- 每条待办渲染为可勾选任务项（`- [ ]`）。手动勾选为 `- [x]` 后，下次同步按日期、课程与标题识别同一条目并保留完成状态；手写完成记录按课程与编号或主题词匹配。
- To Do 标题与公告写法不一致时，条目保留两边名称（例如 `Assignment 5（公告称 Homework assignment 4）`）。
- 自动生成区由 `<!-- bb-sync:begin -->` 与 `<!-- bb-sync:end -->` 包裹，标记之外的手动待办与笔记原样保留；传入 `--course` 时仅更新生成区中对应课程的待办。
- 待办内容未变化时不重写文件，避免只产生更新时间变动。

`due.md` 示例：

````markdown
# Blackboard 待办

> 更新时间：2026-10-14 21:03（本地时间）
> 已检查 5 门课程，发现 8 项待办；按优先级和截止日期排列。
> 其中公告里的测验 1 项、考试 1 项、作业 1 项已一并作为待办列出。
> 另有 1 项公告里的测验/考试日期已过，列在最后仅供回看。
> 完成一项就在前面打勾（`- [ ]` → `- [x]`），下次同步会保留完成状态。
> 括号里的「公告称 …」表示 To Do 名称与公告写法对不上，两个名字都来自 Blackboard。

## 已逾期（1）

- [ ] **2026-10-12**（逾期 2 天） - [CSC5010](https://bb.cuhk.edu.cn/…) - 作业 3 实验报告

## 今天（1）

- [ ] **2026-10-14**（今天） - [MAT1001](https://bb.cuhk.edu.cn/…) - 习题 5

## 明天（1）

- [ ] **2026-10-15**（明天） - [CSC5010](https://bb.cuhk.edu.cn/…) - 【测验】Quiz 2

## 未来 7 天（4）

- [x] **2026-10-17**（还有 3 天） - [ENG1001](https://bb.cuhk.edu.cn/…) - Essay 1 初稿
- [ ] **2026-10-18**（还有 4 天） - [DDA5002](https://bb.cuhk.edu.cn/…) - Assignment 5（公告称 Homework assignment 4）
- [ ] **2026-10-20**（还有 6 天） - [CSC5010](https://bb.cuhk.edu.cn/…) - 【作业】HW4
- [ ] **2026-10-21**（还有 7 天） - [MAT1001](https://bb.cuhk.edu.cn/…) - 【考试】期中考试

## 已过期事件（1）

- [ ] **2026-10-08**（已过 6 天） - [CSC5010](https://bb.cuhk.edu.cn/…) - 【测验】Quiz 1
````

## 作业状态与代提交

源码位置：`src/bb_sync/commands/status.py`、`src/bb_sync/commands/submit.py`。

### 查询提交状态（status）

`bb-sync status` 只读访问课程 My Grades 与作业的 Review Submission History，默认仅显示已提交（`submitted`）、已评分（`graded`）和评分中（`grading`）条目；加 `--all` 包含未提交项（`upcoming`）。

```shell
bb-sync status
bb-sync status --course CSC5010
bb-sync status --course CSC5010 --all
bb-sync --json status --course CSC5010
```

若某项状态显示为「评分中」且附带回执时间与文件名，表示站点已收到提交，当前处于教师评分阶段。

### 代提交作业（submit）

`bb-sync submit` 复用隔离浏览器中的 Blackboard 登录态上传本地文件。默认模式仅预览目标地址、提交方式、文件名与体积，不执行上传；必须显式加 `--yes` 才真正提交。提交以站点回执为准，未确认回执时返回错误。

预览与首次提交：

```shell
bb-sync submit --url "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_691169_1&course_id=_18482_1&mode=view" --file submission.zip
bb-sync submit --url "<同上>" --file submission.zip --yes
```

也可用内部 ID 代替完整 URL，通过重复 `--file` 上传多个附件，并用 `--comment` 附加备注：

```shell
bb-sync submit --course _18482_1 --content _691169_1 --file report.pdf --file code.zip --comment "Final version" --yes
```

目标作业已有提交记录时，普通 `submit` 会停止并报错。确认该作业允许追加提交后，先用 `--resubmit` 预览，再加 `--resubmit --yes` 在提交历史页点击 `Start New` 创建新 attempt（保留旧 attempt）：

```shell
bb-sync submit --url "<同上>" --file revised.pdf --resubmit
bb-sync submit --url "<同上>" --file revised.pdf --resubmit --yes
```

## 成绩查询（grades）

源码位置：`src/bb_sync/commands/grades.py`、`src/bb_sync/blackboard/grades.py`、`src/bb_sync/blackboard/grades_parsing.py`、`src/bb_sync/core/grades.py`。

`bb-sync grades` 只读访问课程 My Grades，按课程分组输出每个评分项的名称、得分、满分、权重（如页面提供）、类别 / 截止、状态、是否已公布，以及课程总评 `Total` / `Weighted Total`（如页面提供）。未公布或无分数的条目以「未公布」/ `-` 占位；页面没有的字段保持占位，不推测数值。默认查询全部未退役课程，`--course` 可重复，`--include-retired` 的语义与 `status` 一致。

```shell
bb-sync grades
bb-sync grades --course CSC5010
bb-sync grades --course CSC5010 --course DDA5002 --include-retired
bb-sync grades --include-stale
bb-sync grades --write
bb-sync --json grades --course CSC5010
```

`--write` 默认关闭；只有显式传入时才把每门课的结果原子写入 `<root>/<课程目录>/grades.md`（覆盖更新，只碰 `grades.md`，不改动课件、公告或 `due.md`）。全程不上传、不提交，也不修改 Blackboard 任何内容。

### 按配置权重估算

在 `config.yaml` 的 `weights` 里按课程代码配置类别权重（如 `weights.CSC5010.Homework: 30`）后，`grades` 会把 My Grades 条目按类别 / 关键词归因到权重表，并额外输出一行「按配置权重估算」：已评分权重、已获得权重与当前折算分，标注来源 `config:<课程代码>`。这只是估算，不代表官方 Total；未配置权重的课程只显示页面数据，不报错。页面原本没有的 `weight` / `category` 字段仍保持留空。

### 旧学期遗留行

状态为 `upcoming`、未公布、无分数，且截止日期早于课程标题里本学期起点（`2026-27 Term 1` → 当年 9 月 1 日，`Term 2` → 次年 1 月 1 日，`Summer` / `Term 3` → 次年 5 月 1 日）的复制遗留行默认隐藏，并在文本输出里提示 `已隐藏 N 条旧学期遗留项，--include-stale 查看`。判定需要同时满足上述条件，因此本学期正常的 upcoming 行、已提交待评分（评分中）的项目、已评分的旧行都不会被隐藏；课程标题里没有学期标记或截止日期无法解析时也不隐藏。加 `--include-stale` 可临时查看这些行，文本里标注「旧学期遗留」，JSON 里标 `stale: true`。

### Total 一致性提示

页面 `Total` / `Weighted Total` 与可见已评分项之和不一致时，文本输出会在总评下加一句提示，说明页面 Total 含学生端不可见的项目、可见项合计仅供参照。判定容差为 0.5 分：优先比较页面 `Total`，缺分数时用 `Weighted Total`；只累加有真实分数与正满分的可见条目（被隐藏或标为 `stale` 的旧学期行不参与）。一致或页面总评为 `-` 时不提示。分数数值一律以网页原值为准，工具不会自行累计、修正总评或臆造缺失项。

## SIS 课程查询与购物车

源码位置：`src/bb_sync/commands/sis.py`。

`bb-sync sis` 自动登录 `vpn.cuhk.edu.cn`，再经 ADFS 进入 `sis.cuhk.edu.cn`。

### 查询课程详情（sis course）

`sis course` 执行只读查询，返回课程简介、学分、Grading basis、教学班、教师、时间地点、容量、Waitlist 与选课限制：

```shell
bb-sync sis course MDS5111 --term next
bb-sync sis course MDS5111 MDS5112 --term 2026-27-2
bb-sync sis course CSC3001 --term 2620 --career UG
bb-sync --json sis course MDS5111 --term next
```

`--term` 默认 `current`（SIS 当前选中学期），支持 `next`、`2026-27-2`、`2620` 或完整标签（如 `"2026-27 Term 2"`）；`--career` 默认 `TPG`（授课型研究生），可选 `UG`、`RPG` 等。Class Search 中的 `grading_basis` 仅区分 Graded 或 Pass-Fail，查看官方考核方式与权重请使用下方的 `sis outline`。

### 查询官方课程大纲（sis outline）

`sis outline` 只读访问 SIS Browse Catalog，查询一门或多门课程的官方 Course Outline，重点展示课程代码与名称、授课语言、先修课、考核方式与权重（Assessment Scheme）、周学时（Course Components）与大纲摘要；`--json` 返回完整结构化字段（含 `assessment`、`prerequisites`、`components`、`syllabus`、`readings`、`teaching_plan`、`grade_descriptors` 与 `has_outline`）：

Windows PowerShell：

```powershell
bb-sync sis outline DDA5001 MDS5111
bb-sync sis outline DDA5001 --career TPG
bb-sync --json sis outline DDA5001 MDS5111
```

macOS zsh / bash：

```bash
bb-sync sis outline DDA5001 MDS5111
bb-sync sis outline DDA5001 --career TPG
bb-sync --json sis outline DDA5001 MDS5111
```

多 offering 课程默认自动寻找包含 Course Outline 的 offering，也可用 `--career`（如 `TPG` / `UG`）限定优先匹配的层次。部分课程在 SIS 中尚未录入大纲时，命令正常返回课程基础信息并将 `has_outline` 设为 `false`。

> SIS Browse Catalog 中的 Course Outline 为校级审批课程大纲（考核占比基准），具体到某一学期不同任课教师仍可能微调，最终以当学期 Blackboard Course Outline 为准。

### 操作选课购物车（sis cart / add / remove）

`sis cart` 只读查看购物车；`sis add` 与 `sis remove` 接收 **Class Nbr**（例如 `1124`，不是课程代码），仅修改 Enrollment Shopping Cart，不点击最终 Enroll，也不影响已正式选上的课程：

```shell
bb-sync sis cart
bb-sync sis add 1124
bb-sync sis remove 1124
bb-sync --json sis cart
```

购物车跟随 SIS 当前开放选课的学期。非当前选课窗口学期的课号或已过选课截止时间时，SIS 会拒绝操作；命令以退出码 1 结束、stdout 为空，并在 stderr 输出 SIS 原文与中文建议。

## OCTE 课程评教

源码位置：`src/bb_sync/commands/cte.py`、`src/bb_sync/octe/survey.py`。

`bb-sync cte` 复用隔离浏览器中的 ADFS 登录态，调用 `octe.cuhk.edu.cn` 的评教接口完成待评教问卷。提交不可撤回，执行前应先用 `--dry-run` 核对每门课的作答：

```shell
bb-sync cte --dry-run
bb-sync cte --dry-run --course MDS5122
bb-sync cte --satisfaction 5 --course MDS5122
bb-sync cte
```

满意度题（`q1`-`q18`）默认选 `6`（范围 `1`-`6`，通过 `--satisfaction` 调整），背景题提供内置默认值，可按需用同名参数覆盖：

| 选项 | 对应字段 | 默认值 |
| --- | --- | --- |
| `--school` | 学院 | `SDS` |
| `--level` | 学历层次 | `Postgraduate` |
| `--year` | 年级 | `Year 1` |
| `--course-type` | 课程类型 | `Major Required` |
| `--gender` | 性别 | `Male` |
| `--language` | 授课语言 | `English` |
| `--attendance` | 上课语言使用比例 | `91-100%` |
| `--hours` | 每周课外投入小时 | `8-11` |
| `--grade` | 预期成绩 | `A` |
| `--comment` | 开放题评语 | 空字符串 |

## 凭据、浏览器与环境体检

源码位置：`src/bb_sync/commands/auth.py`、`src/bb_sync/commands/browser.py`、`src/bb_sync/commands/doctor.py`。

### 凭据管理（auth）

```shell
bb-sync auth login
bb-sync auth status
bb-sync auth logout
```

`auth login` 交互式录入学号与密码并保存到系统钥匙串（Windows 凭据管理器或 macOS 钥匙串），不写入配置文件。`auth logout` 仅删除钥匙串凭据，不清理浏览器 profile 登录态。需要彻底退出或切换账号时，按顺序执行：

Windows PowerShell：

```powershell
bb-sync auth logout
bb-sync browser stop
Remove-Item -Recurse -Force "$HOME\.bb-sync\.browser-profile"
bb-sync auth login
```

macOS zsh / bash：

```bash
bb-sync auth logout
bb-sync browser stop
rm -rf ~/.bb-sync/.browser-profile
bb-sync auth login
```

### 后台浏览器控制（browser）

默认情况下，每条命令结束后自动关闭隔离浏览器。传入 `--keep-open` 保留实例后，可用以下命令查看状态或经 CDP 正常关闭（保留登录态）：

```shell
bb-sync browser status
bb-sync browser stop
```

### 环境体检（doctor）

```shell
bb-sync doctor
bb-sync doctor --skip-network
bb-sync doctor --list
```

`doctor` 检查 Python、git、本机 Chrome / Edge、Blackboard 网络可达性（必查项），以及凭据配置和后台浏览器状态（信息项）。任一必查项缺失时以退出码 7 结束。

## Agent 技能管理

源码位置：`src/bb_sync/commands/skill.py`、`src/bb_sync/core/skill.py`。

`bb-sync` 随 wheel 分发一份标准 agent skill（规范源在 `skills/bb-sync/SKILL.md`），默认安装到 `~/.agents/skills/bb-sync`：

```shell
bb-sync skill install
bb-sync skill status
bb-sync skill update
bb-sync skill install --dir ~/.codex/skills
```

首次运行除 `skill` 外的普通命令时会自动安装该技能；升级 `bb-sync` 后，普通命令会自动更新已安装且未被手动修改的技能。若本地手动改过技能目录，或目标目录不由 `bb-sync` 管理，`install` 与 `update` 会拒绝覆盖；确认放弃本地修改时追加 `--force`。

也支持通过 `skills.sh` 生态直接从 GitHub 安装或更新：

```shell
npx skills add asdukw/cuhk-shenzhen-blackboard-sync --skill bb-sync -g
npx skills update bb-sync -g
```
