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
| `--headed` | 子命令之后 | `run`、`due`、`course list`、`status`、`grades`、`submit`、`sis *`、`cte` | 显示浏览器窗口，用于首次登录、MFA 或观察页面 |
| `--keep-open` | 子命令之后 | `run`、`due`、`course list`、`status`、`grades`、`submit`、`sis *`、`cte` | 命令结束后保留后台浏览器实例，供连续命令复用 |

## 同步课程与待办

源码位置：`src/bb_sync/commands/run.py`、`src/bb_sync/commands/due.py`、`src/bb_sync/commands/course.py`。

### 同步课程资料（run）

`bb-sync run` 复用一次课程目录遍历收集附件和待办，增量同步课件与公告，核对完成后更新 `<root>/due.md`。`--dry-run` 只预览。

下载器按课程目录与附件 URL 记录版本。远端原地替换同名附件时，先校验新文件，再原子替换未改动的本地副本。若本地也有修改，或文件没有版本记录且内容不同，保留本地文件并将远端版本另存。多个来源共用同一文件后，若某个来源内容变化，该版本将单独保存。如果新来源与现有批注逐字节相同，程序会为新来源另存副本，后续更新不会替换批注。

- 已有版本记录和原件时，若 HEAD 与完整 GET 的版本标识冲突，本次报下载失败并保留原件。稍后再同步。
- 若 HEAD 版本标识未变，收到不同正文且无法核实其版本，程序保留原件，提示核对另存的副本。下一次可能再次传输全文。
- 预期非空却收到空正文时，尝试可用的备用通道。仍失败的附件计入 `run.failed`，该课暂停退役提示。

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

启用公告保存且有可归属的公告时，`run` 为相应课程生成 `announcements.md`。若公告归属不明或复查仍缺项，受影响课程保留旧公告。修改默认下载目录或课程文件夹命名见 [config.md](config.md)。

### 生成待办清单（due）与课程管理（course）

`bb-sync due` 只读扫描待办，核对后更新 `<root>/due.md`。它不下载课件，也不写 `announcements.md`。

`bb-sync course list` 列出账号下全部课程的代码、Blackboard 课程 ID、标题、本地目录名与退役状态（已退役课程标记为 `[retired]`）。

仅退役一个学期时，从列表复制课程 ID，例如 `bb-sync course retire _12345_1`。按代码执行 `bb-sync course retire CSC5010` 会跳过所有同码课程，包括以后出现的新学期。

对于已结课的往期课程，可用 `bb-sync course retire` 将其加入配置文件的 `retired` 列表：默认在 `run`、`due`、`status`、`grades` 中跳过（不删除本地已下载文件）；需要临时包含时加 `--include-retired`，或用 `bb-sync course unretire` 恢复。当一门未退役课程连续达到 `stale_days`（默认 30 天）无更新且当前没有尚未到期的未来 deadline 时，`bb-sync run` 会在末尾向 stderr 输出低打扰退役建议。

```shell
bb-sync due
bb-sync due --course CSC5010
bb-sync due --include-retired
bb-sync due --root ./courses
bb-sync due --course CSC5010 --root ./CSC5010-only
bb-sync course list
bb-sync course retire CSC1001 MAT1001
bb-sync course unretire CSC1001
```

### 何时保留原清单

`run` 和 `due` 共用写入保护。首次扫描完整时可以在新目录生成单课清单。之后程序按课程 ID 核对范围，旧版清单则结合课程数量和链接判断。

| 情况 | 清单与后续操作 |
| --- | --- |
| 用 `--course`、`include`、课程退役或学期切换缩小了范围 | 返回 `skipped_scope`，保留原清单。恢复原范围、临时加 `--include-retired`，或用 `--root` 指向新的私人目录 |
| 页面超时、分组数量不符、目录超过 `max_depth`，或复查后仍缺任务和交付要求 | 返回 `skipped_incomplete`，只展示预览。已有清单保持原样，首次扫描不创建清单。检查该课的原始页面、目录深度和旧清单 |
| 旧任务被老师明确撤下 | 先在原页面核实。确认后可勾选旧项再同步。若仍有未匹配的评分列，请继续核对 |
| 扫描完整且覆盖旧范围 | 更新生成区。清单内容和范围都未变化时保留文件及其修改时间 |

跳过待办写入时，`run` 仍可下载已读目录中的附件。没有找到任何课程或发生致命错误时，请先看命令退出码。自动化脚本应再检查 [`due_complete` 和 `due_file_status`](scripting.md#待办扫描状态)。

### 扫描范围与限制

- 课程主页的 To Do 和菜单可以分批加载。程序复核连续快照，只在明确识别出时间分组、正计数和唯一对应的空列表时尝试展开。若按钮被遮挡或悬停后改变用途，会停止点击。极晚出现且没有加载提示的内容仍可能漏读。
- 从公告和 Content 正文中提取作业、阶段、论文要求与 VeriGuide 入口。仅识别页面文字和链接，不打开 VeriGuide、不读附件正文、不新建提交尝试。仅在 PDF 或外站中公布的要求请自行核对。
- My Grades 只作截止日期核对。原生作业的课程与内容 ID 唯一匹配、评分列完整且有独立日期依据、时刻一致时，可跳过详情页。无法确认或存在秒级差异时，回读原生作业的 Due Date。单独查成绩用 `grades`，查提交回执用 `status`。
- 部分只读页面短暂失败会局部重试一次。复查时若找回旧项，却丢了首读的任务、时刻或交付要求，仍保留旧清单，不拼接两次结果。

### 如何阅读和勾选待办

`due.md` 优先显示截止时间冲突，随后依次列出已逾期、交付区间内、今天、明天、未来 7 天、之后、日期未知、日期已过但提交状态待核实的项目，最后列出已过期的测验和考试。考试与测验保留 7 天供回看，作业不受这一期限限制。

- **纸质版和电子版可分别勾选**。若要求「12 月 10 至 11 日随堂交纸质版，此前先上传电子版」，保留区间和两步交付。改期未说明适用哪份副本、年份需推断、时刻含糊或来源不一致时，先核对原文再设提醒。只有「8 点」不能确定上下午。
- **同一公告中的多场测验**按编号和日期分别列出。若原定 27 日的期末考试取消，紧接着明确改为 28 日举行，清单列 28 日，并在「测验与考试变更」中保留摘录。只取消讲座、调整考场或提及可能改期，不会因此撤下考试。
- **同课的任务别名**可合并，例如 `HW4` 与 `Assignment 4`。即使在同一天，`Assignment 5` 与 `Homework assignment 4` 也分别保留。阶段、作业入口和交付物不同的项目分别核对。缺少可靠名称时显示「未命名提交」并提示核对。
- **记录个人进度**时，将 `- [ ]` 勾成 `- [x]`。有 Content ID 的作业按课程和内容 ID 恢复勾选，子步骤还需核对文字。其他条目核对课程、日期、类型和标题。无法唯一匹配时保持未勾选。勾选、已有入口或日期已过均无法证明实际提交状态。
- 请将**手写笔记**放在 `<!-- bb-sync:begin -->` 与 `<!-- bb-sync:end -->` 生成区之外。区外文字原样保留。手写完成记录仅匹配课程代码唯一且同日同名的普通 To Do。

`due.md` 节选，省略自动生成的标记和空分组。

```markdown
## 测验与考试变更

- CSC5010 · 期末考试 · 2026-12-27 → 2026-12-28 · 原定 12 月 27 日的期末考试取消，改为 12 月 28 日举行

## 未来 7 天（2）

- [x] **2026-12-26**（还有 2 天） — [DDA5002](https://bb.cuhk.edu.cn/…) — Assignment 5
- [ ] **2026-12-28**（还有 4 天） — [CSC5010](https://bb.cuhk.edu.cn/…) — 【考试】期末考试
```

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

加载未完成或同一轮采样中已见得分变成占位符、截止时间精度降低时，程序保留原成绩文件。磁盘满等写入错误可能只出现在 stderr。使用脚本时请[逐课确认写入结果](scripting.md#确认成绩文件已写入)。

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

`--term` 默认 `current`（SIS 当前选中学期），支持 `next`、`2026-27-2`、`2620` 或完整标签（如 `"2026-27 Term 2"`）；`--career` 默认 `TPG`（授课型研究生），可选 `UG`、`RPG` 等。SIS 的 `grading_basis` 仅区分 Graded 或 Pass-Fail，不含平时、期中、期末的具体权重占比。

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
