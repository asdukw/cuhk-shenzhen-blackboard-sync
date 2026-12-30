# bb-sync

**港中深（香港中文大学·深圳 / CUHK-Shenzhen / CUHKSZ）Blackboard 课件下载与课程资源自动同步 CLI**

登录 `bb.cuhk.edu.cn`，把课件、作业和指导 / 实验（tutorial / lab）增量下载到本地，把公告和全部课程的待办整理成 Markdown。重复运行时会跳过已经下载的文件。

*Blackboard course material sync CLI for CUHK-Shenzhen students.*

[![CI](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/asdukw/cuhk-shenzhen-blackboard-sync)](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS-lightgrey)](#安装)

> **适用边界**：只适配香港中文大学（深圳）的 `bb.cuhk.edu.cn`（课程同步）、
> `vpn.cuhk.edu.cn` + `sis.cuhk.edu.cn`（SIS 课程查询）与 `octe.cuhk.edu.cn`（OCTE 评教），
> 三者共用本机钥匙串凭据；Blackboard、SIS、OCTE 均走 ADFS SSO，SIS 需先登录学校 VPN。
> 其他学校、其他 Blackboard 站点请勿安装。支持 Windows 10/11（PowerShell）与 macOS（Intel / Apple Silicon，zsh / bash）。

## 它解决什么问题

Blackboard 上的东西散在「课程内容」「作业」「公告」几个入口，一学期下来几十上百个文件，靠手动点、手动记截止日期很容易漏。bb-sync 把这些收进本地一个目录：

- 课件、作业、指导按课程归好类。重跑只下新增的，结束时逐条列出本轮真正新下载的文件。
- 有公告的课程会生成一份 `announcements.md`。没有公告的课程不生成，`bb-sync due` 也不写这个文件。
- 全部课程的待办汇总成一份 `due.md`，按「截止时间冲突 → 已逾期 → 交付区间内 → 今天 → 明天 → 未来 7 天 → 之后 → 日期未知 → 日期已过，提交状态待核实 → 已过期事件」排好序。同时检查 To Do、公告、Content、My Grades 和原生作业的系统截止时间，识别正文中的提交要求及 VeriGuide 作业入口。每条待办都是可勾选的任务列表（`- [ ]`），做完勾上 `- [x]`，下次同步保留完成状态。生成区由 `<!-- bb-sync:begin -->` / `<!-- bb-sync:end -->` 包住，标记之外你自己加的待办、笔记和完成记录会原样保留。
- 同一门课里，`HW4` 和 `Assignment 4` 这样的明确别名可以匹配。即使同日截止，`Assignment 5` 与 `Homework assignment 4`、`Lab 1-2` 与 `Lab 12` 也各自保留，分别勾选。

它不回传作业、不代签到；`status` 只读展示你本来就能看到的成绩与提交状态，不会修改站点内容，也绕不过任何权限。

## 长什么样

`bb-sync run` 的真实输出分三段。先启动后台浏览器、登录、列出课程，再打印一份「同步计划」，写明每个课程代码会落到哪个本地目录：

![bb-sync run 的同步计划：登录成功后列出 7 门课程到本地目录的映射](docs/images/run-plan.png)

跑完是汇总，说明这轮新下载了什么、跳过了多少已存在的文件。最后是逐条待办明细，逾期的红色，测验和考试带类型标签：

![bb-sync run 的汇总、新下载明细与待办明细](docs/images/run-summary.png)

下面的文本示例可以直接复制。课程名和文件名是虚构的，链接缩写为 `…`，实际每条都指回对应的 Blackboard 课程页。

`due.md`：

````markdown
# Blackboard 待办

> 更新时间：2026-10-14 21:03（本地时间）
> 已检查 5 门课程，发现 8 项待办；按优先级和截止日期排列。
> 其中公告里的测验 1 项、考试 1 项、作业 1 项已一并作为待办列出。
> 另有 1 项公告里的测验/考试日期已过，列在最后仅供回看。
> 完成一项就在前面打勾（`- [ ]` → `- [x]`），下次同步会保留完成状态。

## 已逾期（1）

- [ ] **2026-10-12**（逾期 2 天） — [CSC5010](https://bb.cuhk.edu.cn/…) — 作业 3 实验报告

## 今天（1）

- [ ] **2026-10-14**（今天） — [MAT1001](https://bb.cuhk.edu.cn/…) — 习题 5

## 明天（1）

- [ ] **2026-10-15**（明天） — [CSC5010](https://bb.cuhk.edu.cn/…) — 【测验】Quiz 2

## 未来 7 天（4）

- [x] **2026-10-17**（还有 3 天） — [ENG1001](https://bb.cuhk.edu.cn/…) — Essay 1 初稿
- [ ] **2026-10-18**（还有 4 天） — [DDA5002](https://bb.cuhk.edu.cn/…) — Assignment 5
- [ ] **2026-10-20**（还有 6 天） — [CSC5010](https://bb.cuhk.edu.cn/…) — 【作业】HW4
- [ ] **2026-10-21**（还有 7 天） — [MAT1001](https://bb.cuhk.edu.cn/…) — 【考试】期中考试

## 已过期事件（1）

- [ ] **2026-10-08**（已过 6 天） — [CSC5010](https://bb.cuhk.edu.cn/…) — 【测验】Quiz 1
````

下载目录：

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

## 安装

需要 Git 和 Chrome 或 Edge。安装 bb-sync 有两个办法：uv 会自己准备兼容的 Python 3.11+ 并隔离安装，不需要预先装 Python；已经装了 Python 3.11+ 的话也可以直接用 pip。浏览器会探测常见安装位置，Windows 自带的 Edge 直接可用。

### Windows

在 PowerShell 中执行：

```powershell
winget install --id Git.Git -e
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

也可以自己装 Google Chrome。

### macOS

推荐先安装 [Homebrew](https://brew.sh/)，再执行：

```bash
brew install git uv
brew install --cask google-chrome
```

如果已经安装 Chrome 或 Edge，可跳过最后一条。Edge 的 cask 名称为 `microsoft-edge`。

### 安装 bb-sync（Windows / macOS 相同）

用 uv 安装，重开终端后执行：

```bash
uv tool install bb-sync
bb-sync doctor
bb-sync skill install
```

`bb-sync skill install` 会把随包分发的 agent skill 复制到 `~/.agents/skills/bb-sync`。Python wheel 安装不会执行 post-install 脚本，所以实际落盘发生在第一次运行普通 `bb-sync` 命令时（自动安装）；也可以提前显式运行 `bb-sync skill install`。升级 bb-sync 后，下一次普通命令会自动更新已安装且未被手改的技能，也可以手动运行 `bb-sync skill update`。

也可以直接从 GitHub 安装（跟随 `main` 上的最新代码）：

```bash
uv tool install git+https://github.com/asdukw/cuhk-shenzhen-blackboard-sync
```

已经装了 Python 3.11 或更新版本时，改用 pip 也行，这条路不需要 uv：

```bash
pip install --user bb-sync
```

macOS 上一般用 `pip3 install --user bb-sync`。pip 把命令装进 Python 自己的脚本目录；提示找不到 `bb-sync` 就用 `python -m bb_sync`，例如 `python -m bb_sync doctor`，或者改用 `pipx install bb-sync`。

`bb-sync doctor` 检查环境。刚安装时凭据显示「未配置」、浏览器后端显示「未运行」，都正常。uv 装的如果提示找不到 `bb-sync`，执行 `uv tool update-shell`，再重开终端。

## 首次使用

保存学号和密码：

```bash
bb-sync auth login
```

密码会保存在 Windows 凭据管理器或 macOS 钥匙串，不会写入配置文件。macOS 首次访问时可能弹出钥匙串授权提示，选择允许即可。

第一次同步如果想看到登录过程（或手动完成验证码），可以用有头模式：

```bash
bb-sync run --headed
```

这条命令会用你机器上的 Chrome（没有则用 Edge）打开一个窗口，登录一次即可。之后同步直接运行：

```bash
bb-sync run
```

浏览器默认在后台运行，没有窗口，跑完自动关闭，不在你机器上留下进程。登录状态保存在 `~/.bb-sync/.browser-profile/` 下，跨次运行保留，所以不必每次登录。

想让窗口在命令结束后留在屏幕上（例如连续跑几条命令、观察页面），用 `--headed --keep-open`，之后用 `bb-sync browser stop` 关闭。

## 文件位置

默认下载到用户主目录下的 `courses`：

- Windows：`C:\Users\<你>\courses`
- macOS：`/Users/<你>/courses`

每门课一个文件夹：

- 课件 → `lectures/`
- 作业 → `assignments/`
- 指导 / 实验（tutorial / lab） → `tutorials/`
- 公告 → `announcements.md`（没有公告的课程不会生成）

课程根目录还会生成 `due.md`：

- 按「截止时间冲突 → 已逾期 → 交付区间内 → 今天 → 明天 → 未来 7 天 → 之后 → 日期未知 → 日期已过，提交状态待核实 → 已过期事件」排序。公告里带日期的课堂测验、考试和作业截止时间也计入。
- 勾选按课程 ID 与内容 ID 保留。作业改名或改期后，只要这两个 ID 不变，个人进度就会保留。单列的 My Grades 记录与同日同名的作业分别保留勾选。仅凭同名评分日期，不会把旧勾选转给新的作业入口。手写完成记录仅在课程代码唯一、日期和完整任务名都可核对时匹配普通 To Do。跨学期或重名导致归属不明时，任务保持未勾选并提示核对。
- 同一公告里明确列出的多份作业会分开列出。项目按编号、阶段和交付物区分。明确要求打包在同一入口时保留一项。旧勾选无法对应到某个新阶段时，各项保持未勾选并提示核对。
- 纸质版和电子版分别核对。两份原本有不同期限时，明确指定副本的改期只更新该份，明确统一延期时更新两份。若只写「现延期至」而没有指明范围，会列出原期限与新时间，提示核对。即使两者共用截止日期，或一项有单日截止、另一项有提交区间，也会检查每项要求。未勾选任务丢失交付方式、日期、区间或同日时刻精度时，会复查该课。复查仍无法确认时保留旧清单。
- 一则公告安排多场测验或考试时，逐场匹配编号与日期。已过期的第一场不会遮住后面的安排。同日不同编号各自保留，重复公告去重。To Do 与同名考试公告的勾选互相独立。考完的测验和考试归入最后的「已过期事件」，保留 7 天。
- 公告中的报名、请假、复习和成绩发布日期不作为考试日期。明确作废的旧安排会被排除。公告先取消原安排、紧接着明确给出同一场考试的新日期时，按一次改期处理。考试日期附有时刻、星期或考场时，仍按举行日列出，不会因同句取消讲座而撤下考试。明确改期或取消的场次在「测验与考试变更」中保留公告摘录。取消通知只有在课程、类型、标题和原日期唯一对应时，才能撤下旧清单里的未勾选项。延期后未定新日期的场次请核对原公告。
- 待办内容和课程范围都没变时不重写文件。只有扫描完整且没有待办时才显示 Congratulations。
- `due` 只读课程页面，`run` 复用同一次 Content 遍历来收集附件。两者都在课程主页同时读取菜单和 To Do，分别核对完整性。等菜单加载时也会检查新出现的任务和截止时间变化。My Grades 中同名记录即使只有一行标有日期，也会单独列出该日期并提示核对归属。对原生作业，先按课程批量读取评分列。仅在课程和内容 ID 唯一匹配、日期有独立依据且时间一致时跳过详情页。接口不可用或记录不全时恢复逐项读取。缺少日期、有秒级差异或需核对时，回读该作业默认折叠的 Due Date。
- 读取超时或暂时断线时，只重试失败的目录或页面一次。评分列接口失败直接改读详情。扫描不会点击新建尝试、上传文件、打开 VeriGuide 或解析附件正文。
- 课程、菜单、目录、公告和 To Do 可能分批出现。扫描会等待首屏加载并核对已见条目，耗时可能增加。隐藏的空提示不能证明列表为空。折叠组已加载的任务可直接读取。仅对计数明确、标题可识别且控制本组空列表的时间分组按钮尝试展开，遇到遮罩或悬停后按钮变更就停止。空分组缺少计数和可见空提示时，复查仍无法确认就只展示预览，保留旧清单。
- 若仅在 To Do 出现的未勾选任务消失，或原有截止日期、同日时刻精度丢失，会复查对应课程。此保护覆盖今天、未来及日期未知的任务。同名已勾选项、过期项、成绩页补出的日期或交付区间都不能替代缺失的精确截止日。复查找回旧任务却丢失首读的新任务或时刻时，只展示首读预览，保留旧清单。确认老师撤下任务后可勾选旧项再同步。
- 未勾选的独立评分日期消失时，先复查该课 My Grades。同名作业迁移到新入口后，另一个日期的评分记录仍须单独核实。正文只有日期或区间时，其他来源补足的精确日期、同日时刻或秒数丢失也会触发保护。
- 同一份未勾选作业合并了 To Do、公告或 My Grades 的信息后，整项消失也会触发保护。例如，To Do 和公告曾给出不同的日期，本轮只读到其中一方，复查后仍不能确认时会保留旧清单。两边都明确改到同一天且时刻一致时可正常更新。
- 同一次扫描中，若复查找回旧作业却丢失新作业的正文、字数限制或某一步的交付日期，也会保留旧清单。纸质版和电子版的交付时间分别核对。
- 旧清单中未勾选的纯公告作业消失，或测验、考试在 7 天回看期内消失，会额外复查一次全局公告页。复查仍缺失时，保留旧清单和受影响课程的公告文件。普通的单项改期可正常更新。同一作业出现多个冲突截止时间时，旧清单里的多行可归并为一项。缺少其中一个未确认的日期时，先保留原清单供核对。确认任务已撤下后，可在旧清单勾选该项再同步。
- 公告作业同日丢失截止时刻也会复查。复查时会一并核对其他课程的新增和变更。仅取消讲座、调整考场或假设可能取消，均不足以撤下测验。旧清单标有截止时间冲突时，会重新读取原生作业详情，避免因来源缺失而误清提示。
- 菜单和目录需要连续多次读取一致。上次未勾选的 Content 任务消失，或带日期的评分列找不到原生入口时，会额外复查对应课程一次。复查仍有缺口时仅提供预览，保留旧清单。若确认老师已撤下某项，可在旧清单勾选该项后重跑。仍有未匹配的评分列时会继续提示核对。
- 同一公告可能属于多门已选课时，保留明确归属的预览和待核对标题，暂停更新受影响课程的公告文件和全局待办。正文读取失败时，`run` 仍尝试提取已确认目录内可读的附件和子目录。
- 例如，老师写了「12 月 10 至 11 日随堂交纸质版，此前先提交电子版」，清单会保留日期区间，标出需要核对的日期。交付步骤可单独勾选。个人勾选和日期已过均无法证明实际提交情况。
- 只有公告提到的论文、报告、代码上传和分阶段项目也会检查。明确要求提交且有期限，但无法确认作业名称时，保留原文并列入「待核对」。免交说明、示例和参考解答会单独筛查。若公告指明提交入口，会按完整名称核对。未指明入口的项目视频要求单列待核对，不会自动继承同日项目的勾选。作业不受 7 天回看限制。
- 公告和正文分别核对学生提交要求和教师发布的资料。例如，`not due until` 后的日期仍是截止日期，`no deadline extensions` 只表示不延期。只免交纸质版或视频时，仍核对论文或报告的期限。学生通过已发布的入口提交、老师明确公布延期后的日期，均按交付要求核对。拒绝延期、讲座改期和提交反馈的发布时间不会改写作业截止时间。含答案或模板的公告可以另行发布新作业。
- 参考文献后的“三、提交要求”和 `Submission Deadline` 等明确章节重新参与日期核对。选题列表和参考文献内的示例日期不作为提交期限。标题含 Slides 时检查是否明确要求提交幻灯片。公告中辅导课上交的作业会保留，另行报名、预约或评教的期限会分开过滤。
- 截止时间不一致的项目优先列出并保留各来源原文。请在 BB 核实后再设提醒。评分列无法替代详情时，仍保留按作业 ID 唯一匹配的截止时间。只有评分列提供日期，或系统截止栏无法解析时，会提示核对。
- `8pm`、`晚上8点` 等明确时刻会参与截止核对。遇到“8点”这样无法确定上下午的写法，会保留原文并提示核对。对原生作业，正文或公告中的时刻未识别或与评分列冲突时，会回读作业详情。
- 同一任务同日有多个交付时刻时，清单会列出候选并提示核对。公告和正文改期只采用新期限对应的时刻。若改期后只写「待定」，旧截止时间仅保留在原文中。考试和测验的举行日单独保留，同名评分项的截止日有出入时，两项都会提示核对。
- 正文的单日和日期区间缺少年份时都会参考课程学年，公告优先参考发布日期。能用其他来源的同月同日校准时采用该年份，缺少佐证时清单会注明「年份为推断」。
- 如果 To Do、公告、Content、My Grades 或必要的作业详情最终读取失败，子目录超出 `max_depth`、分组数量对不上，或找不到指定的课程，`run` 和 `due` 会提示核对 Blackboard，只预览已读到的项目。已有 `due.md` 连同勾选和笔记原样保留，首次扫描不完整也不会创建文件。`run` 的附件下载不受这项保护影响。

要修改下载目录：

```bash
bb-sync config set root "~/University/courses"
```

Windows 也可以使用 `bb-sync config set root "D:/University/courses"`。更完整的配置说明见 [docs/config.md](docs/config.md)。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `bb-sync run` | 增量同步全部课程并更新 `due.md` |
| `bb-sync run --headed` | 显示浏览器，适合首次登录或观察登录过程 |
| `bb-sync run --course CSC5010` | 只同步指定课程，可重复使用。范围缩小时只预览待办 |
| `bb-sync run --dry-run` | 预览下载和待办，不写文件 |
| `bb-sync run --root <目录>` | 本次同步到指定目录（临时覆盖配置里的 `root`） |
| `bb-sync run --keep-open` | 跑完保留浏览器（配合 `--headed` 才能看到窗口；连着跑多条命令） |
| `bb-sync due` | 扫描全部课程的 To Do、公告、Content、My Grades、评分列和必要的作业详情，生成 `due.md` |
| `bb-sync due --course CSC5010` | 只整理指定课程，保留范围更广的原清单 |
| `bb-sync due --root <目录>` | 本次把 `due.md` 写到指定目录（临时覆盖配置里的 `root`） |
| `bb-sync course list` | 列出账号下的课程 |
| `bb-sync sis course MDS5111 --term next` | 只读查询 SIS 中下一教学学期的课程信息 |
| `bb-sync sis course MDS5111 MDS5112 --term 2026-27-2` | 一次查询多门课（可指定学期） |
| `bb-sync sis cart` | 查看 SIS 购物车当前内容 |
| `bb-sync sis add 1124` | 把 Class Nbr 1124 加入购物车（不正式选课） |
| `bb-sync sis remove 1124` | 从购物车移除 Class Nbr 1124 |
| `bb-sync status` | 只读查询已提交 / 已评分 / 评分中的作业，显示回执时间与文件名 |
| `bb-sync status --all` | 连未提交 / Upcoming 项一起显示 |
| `bb-sync cte` | 一键完成 OCTE 待评教问卷（满意度题全选最高档，背景题用默认值） |
| `bb-sync cte --dry-run` | 只预览每门课的作答，不提交 |
| `bb-sync cte --course MDS5122` | 只提交指定课程（可重复） |
| `bb-sync skill install` | 安装随包的 agent skill 到 `~/.agents/skills/bb-sync` |
| `bb-sync skill status` | 查看已安装技能是否最新 |
| `bb-sync skill update` | bb-sync 升级后更新已安装技能 |
| `bb-sync submit --url "<作业页地址>" --file <文件>` | 预览作业提交计划（不上传） |
| `bb-sync submit --url "<作业页地址>" --file <文件> --yes` | 复用已有登录态，把文件提交到该作业 |
| `bb-sync submit --url "<作业页地址>" --file <文件> --resubmit --yes` | 已有提交时点击 Start New 追加一次提交，保留旧 attempt |
| `bb-sync auth login` / `logout` / `status` | 录入、删除、查看已保存的凭据 |
| `bb-sync config show` | 显示配置文件内容 |
| `bb-sync config set <键> <值>` | 修改配置；另有 `get` / `unset` / `edit` / `path` / `init` |
| `bb-sync browser status` | 查看后台浏览器是否在运行（`--keep-open` 留下的实例） |
| `bb-sync browser stop` | 关闭后台浏览器（登录态保留） |
| `bb-sync doctor` | 检查环境是否就绪（`--skip-network` 跳过网络检查） |
| `bb-sync --help` | 查看完整帮助 |

`--headed` / `--keep-open` 对 `bb-sync due` / `bb-sync status` 同样适用。

`due.md` 的生成区会记录本次检查的课程 ID。若本次未覆盖原清单中的课程（包括使用 `--course`、调整 `include` 或学期切换），程序会跳过写入。可以恢复原范围后重试，或用 `--root` 指定新目录单独保存。旧版清单会先按已检查的课程数和待办里的课程链接核对范围。脚本应检查 [待办扫描状态](docs/scripting.md#待办扫描状态)。

### OCTE 评教

`bb-sync cte` 会直接提交问卷，提交后无法撤回。先用 `bb-sync cte --dry-run` 核对每门课的实际答案。
正式提交前，stderr 会提示哪些背景字段采用了默认值，哪些未匹配问卷选项。提示只列参数名，命令会继续执行。
如果部分失败，先按 stderr 中的班次清单和预览结果核对，再决定如何处理尚未完成的问卷。

### 代提交作业

`submit` 用 `run` 已经建好的浏览器登录态，不需要再登一次：

```shell
# 1. 先预览：只有目标地址、文件名与体积，不会上传
bb-sync submit --url "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_691169_1&course_id=_18482_1&mode=view" --file submission.zip

# 2. 确认无误后加 --yes 真正提交
bb-sync submit --url "<同上>" --file submission.zip --yes
```

也可以不给整条 URL，直接用内部 ID：`--course _18482_1 --content _691169_1`。`--file` 可重复，一次挂多个附件；确认提交后，命令最多点击一次提交按钮。等待跳转超时时只检查当前页的回执，不会刷新或再次点击。若结果未知，请先到 Blackboard 核对提交历史和文件名，避免重复提交。

已有提交记录时，普通 `submit` 会停止，不会重复提交。确认该作业允许追加提交后，先加 `--resubmit` 预览追加计划，核对目标、附件和“追加提交”模式无误后，再加 `--resubmit --yes`：

```shell
bb-sync submit --url "<同上>" --file revised.pdf --resubmit
bb-sync submit --url "<同上>" --file revised.pdf --resubmit --yes
```

`--resubmit` 会在提交历史页点击 `Start New`，确认进入新的 attempt 上传表单后再提交；此前 attempt 仍保留在 Blackboard 历史中。作业尚未提交过时，直接按首次提交流程处理。

### 查询提交状态

`status` 读取 My Grades 和作业的 Review Submission History，只做只读访问：

```shell
bb-sync status --course CSC5010
bb-sync status --course CSC5010 --all
bb-sync --json status --course CSC5010
```

默认只列已提交、已评分和评分中的项目；`--all` 连未提交项一起显示。输出里的「回执」来自 Blackboard 的提交历史，「文件」是该次提交的文件名。像 `Project 4` 显示「评分中」但仍有回执，说明提交已经收到，当前只是评分状态。

### 查询 SIS 课程信息

`sis course` 会先登录学校 VPN，再经 ADFS 进入 SIS Class Search，只读查询课程详情：

```shell
bb-sync sis course MDS5111 --term next
bb-sync sis course MDS5111 MDS5112 --term 2026-27-2
bb-sync --json sis course MDS5111 --term next
```

默认查 SIS 当前选中的学期；`--term next` 查下一个学期，也支持 `--term 2620` 或
`--term "2026-27 Term 2"`。`--career` 默认 `TPG`（Postgraduate Taught）。
输出包含教学班、教师、上课时间地点、容量、学分、Grading basis、简介与选课限制。
SIS 的 `grading_basis` 只表示 Graded / Pass-Fail，不代表具体考核分项占比；分项权重以
任课老师在课程开始时公布的要求为准。

### 操作 SIS 购物车

`sis cart` / `sis add` / `sis remove` 复用同一登录态操作 Enrollment Shopping Cart：

```shell
bb-sync sis cart
bb-sync sis add 1124
bb-sync sis remove 1124
bb-sync --json sis cart
```

参数是 **Class Nbr**（课程详情里的 `Class Number`，如 `1124`），不是课程代码。`add` 只把
教学班放进购物车，**不会**点最终的 Enroll；`remove` 只从购物车移除，不影响已经正式选上的课。
购物车跟随 SIS 当前开放选课的学期：Term 2 的课号在 Term 1 选课窗口里会被拒绝
（`The class number entered is not valid for this term.`），Term 1 已过截止时间则返回
`The last day to enroll has passed.`。这些拒绝原因会原样输出到 `message`，不会伪装成成功。
等下学期选课窗口开放后，同样的命令即可加入 Term 2 的课。
被 SIS 拒绝时命令以非零退出码结束，`message` 保留 SIS 原文，`hint` 给出中文建议。

### 给 Agent 安装技能

bb-sync 包内带一份 `bb-sync` agent skill，指导 Codex / Claude Code 等 agent 正确使用本 CLI：

```shell
bb-sync skill install
bb-sync skill status
bb-sync skill update
```

默认安装到 `~/.agents/skills/bb-sync`；需要装到别的技能根目录时用 `--dir`：

```shell
bb-sync skill install --dir ~/.codex/skills
```

首次安装 bb-sync 后，第一次运行普通命令会自动安装技能；`skill` 子命令本身不会触发自动安装 / 更新，方便先用 `skill status` 检查。`skill status` 会区分「已是最新」「有更新」「已修改」「非 bb-sync 管理」。已安装且未被手改的技能会在下次普通命令时自动更新；手动改过技能后，更新会拒绝覆盖，确认不需要保留修改时加 `--force`。

这份技能也遵循标准 `skills/<name>/SKILL.md` 布局，可以直接从 GitHub（并由 skills.sh 索引）安装或更新：

```shell
npx skills add asdukw/cuhk-shenzhen-blackboard-sync --skill bb-sync -g
npx skills update bb-sync -g
```

## 遇到问题

- **`bb-sync` 找不到**：重开终端，或执行 `uv tool update-shell`。
- **连不上 Blackboard**：校外也能直接访问，不需要学校 VPN；先运行 `bb-sync doctor` 看网络那一项，多数是本机代理无法转发 HTTPS 导致的，关掉代理再试一次。
- **环境检查不通过**：按 `bb-sync doctor` 的提示安装或配置缺失项。
- **想留住浏览器窗口**：默认跑完会自动关；用 `--headed --keep-open` 才会保留可见窗口，之后用 `bb-sync browser status` 看状态、`bb-sync browser stop` 关闭（不影响登录态）。
- **登录失败**：运行 `bb-sync auth status` 查看凭据，再用 `bb-sync run --headed` 重试。
- **更换密码**：重新运行 `bb-sync auth login`。
- **换账号 / 彻底退出登录**：`bb-sync auth logout` 只删除钥匙串里的凭据，浏览器 profile 里的登录态仍然有效；先 `bb-sync browser stop`，再删除 `~/.bb-sync/.browser-profile/`。要换账号，重新运行 `bb-sync auth login` 录入新账号。

更多问题欢迎[开 Issue](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/issues)。

## 文档

- [docs/config.md](docs/config.md)：配置文件、目录映射与全部配置项
- [docs/scripting.md](docs/scripting.md)：`--json` 输出结构与退出码，方便接脚本
- [CONTRIBUTING.md](CONTRIBUTING.md)：开发流程与质量门禁
- [CHANGELOG.md](CHANGELOG.md)：版本变更记录

## 免责声明

本工具只读取你自己账号里本来就能看到的内容，登录凭据保存在本机系统钥匙串中，不会上传到任何第三方。命令成功后会检查新版本，结果缓存 24 小时，每天最多请求一次 GitHub Releases API。请求只发送 `bb-sync/<版本号>` 作为 User-Agent，不携带任何个人信息。设置环境变量 `BB_SYNC_NO_UPDATE_CHECK=1` 可关闭该检查。

课程资料版权归香港中文大学（深圳）及各任课教师所有，**仅供个人学习使用，请勿二次分发**。使用本工具产生的一切后果由使用者自行承担。

## License

[MIT](LICENSE)
