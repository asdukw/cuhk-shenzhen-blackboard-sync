# bb-sync

**港中深（香港中文大学·深圳 / CUHK-Shenzhen / CUHKSZ）Blackboard 课件下载与课程资源自动同步 CLI**

登录 `bb.cuhk.edu.cn`，把课件、作业和指导 / 实验（tutorial / lab）增量下载到本地，把公告和全部课程的待办整理成 Markdown。重复运行时会核验远端版本：未更新的跳过，远端更新则替换未修改的本地文件，本地改过的文件原样保留并另存远端副本。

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

- 课件、作业、指导按课程归好类。重跑会按远端 `ETag` / `Last-Modified` 与本地摘要增量核验：未更新的跳过，老师原地替换的同名附件自动更新，本地改过的文件原样保留并将远端版本另存提醒；结束时逐条列出本轮新落盘的文件。
- 有公告的课程会生成一份 `announcements.md`。没有公告的课程不生成，`bb-sync due` 也不写这个文件。
- 全部课程的待办汇总成一份 `due.md`，按「已逾期 → 今天 → 明天 → 未来 7 天 → 之后 → 日期未知 → 已过期事件」排好序。公告里带日期的课堂测验、考试和作业截止时间也一并计入。每条待办都是可勾选的任务列表（`- [ ]`），做完勾上 `- [x]`，下次同步保留完成状态。生成区由 `<!-- bb-sync:begin -->` / `<!-- bb-sync:end -->` 包住，标记之外你自己加的待办、笔记和完成记录会原样保留。
- To Do 名称与公告写法对不上时（例如教务把 HW4 的作业容器命名成 `Assignment 5`），条目会渲染成 `Assignment 5（公告称 Homework assignment 4）`，两个来源的名字都保留，不静默二选一。

`run` / `due` / `status` / `sis course` / `sis cart` 对站点只做只读访问，不修改任何内容；`submit` 必须显式加 `--yes` 才会上传提交，`sis add` / `remove` 只改购物车不正式选课，`cte` 支持先 `--dry-run` 预览。工具不代签到，也绕不过任何权限。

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
> 括号里的「公告称 …」表示 To Do 名称与公告写法对不上，两个名字都来自 Blackboard。

## 已逾期（1）

- [ ] **2026-10-12**（逾期 2 天） — [CSC5010](https://bb.cuhk.edu.cn/…) — 作业 3 实验报告

## 今天（1）

- [ ] **2026-10-14**（今天） — [MAT1001](https://bb.cuhk.edu.cn/…) — 习题 5

## 明天（1）

- [ ] **2026-10-15**（明天） — [CSC5010](https://bb.cuhk.edu.cn/…) — 【测验】Quiz 2

## 未来 7 天（4）

- [x] **2026-10-17**（还有 3 天） — [ENG1001](https://bb.cuhk.edu.cn/…) — Essay 1 初稿
- [ ] **2026-10-18**（还有 4 天） — [DDA5002](https://bb.cuhk.edu.cn/…) — Assignment 5（公告称 Homework assignment 4）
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

- 按「已逾期 → 今天 → 明天 → 未来 7 天 → 之后 → 日期未知 → 已过期事件」排序。公告里带日期的课堂测验、考试和作业截止时间也计入。
- 每条待办带 `- [ ]` 复选框，勾选状态跨次同步保留；手写的完成记录也会按「课程 + 编号 / 主题词」认回同一条待办。考完的测验和考试归入最后的「已过期事件」，保留 7 天。
- 「更新时间」只在待办内容变化时刷新。内容没变就不重写；没有待办时显示 Congratulations。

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
| `bb-sync run --course CSC5010` | 只同步指定课程，可重复使用（`due.md` 也只保留这些课程） |
| `bb-sync run --dry-run` | 预览下载和待办，不写文件 |
| `bb-sync run --root <目录>` | 本次同步到指定目录（临时覆盖配置里的 `root`） |
| `bb-sync run --keep-open` | 跑完保留浏览器（配合 `--headed` 才能看到窗口；连着跑多条命令） |
| `bb-sync due` | 扫描全部课程的 Due / To Do 与公告里的测验、考试和作业 deadline，生成 `due.md` |
| `bb-sync due --course CSC5010` | 只整理指定课程的待办（`due.md` 也只保留这些课程） |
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

`--headed` / `--keep-open` 对 `due` / `status` / `submit` / `sis` / `cte` 同样适用（`course list` 也支持 `--keep-open`）。用 `--course` 时，`due.md` 的生成区只保留所选课程的待办；标记之外的手动内容仍原样保留。

### 代提交作业

`submit` 用 `run` 已经建好的浏览器登录态，不需要再登一次：

```shell
# 1. 先预览：只有目标地址、文件名与体积，不会上传
bb-sync submit --url "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_691169_1&course_id=_18482_1&mode=view" --file submission.zip

# 2. 确认无误后加 --yes 真正提交
bb-sync submit --url "<同上>" --file submission.zip --yes
```

也可以不给整条 URL，直接用内部 ID：`--course _18482_1 --content _691169_1`。`--file` 可重复，一次挂多个附件；提交后以站点回执为准，没等到回执会报错提示你到页面确认，不会假装成功。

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

- [docs/config.md](docs/config.md)：配置文件、环境变量、目录映射与全部配置项
- [docs/scripting.md](docs/scripting.md)：`--json` 输出结构与退出码，方便接脚本
- [docs/architecture.md](docs/architecture.md)：模块职责与核心实现约定（面向开发者）
- [docs/testing.md](docs/testing.md)：离线测试分层、隔离夹具与手工验证（面向开发者）
- [CONTRIBUTING.md](CONTRIBUTING.md)：开发流程与质量门禁
- [CHANGELOG.md](CHANGELOG.md)：版本变更记录

## 免责声明

本工具只读取你自己账号里本来就能看到的内容，登录凭据保存在本机系统钥匙串中，不会上传到任何第三方。命令成功后会检查新版本，结果缓存 24 小时，每天最多请求一次 GitHub Releases API。请求只发送 `bb-sync/<版本号>` 作为 User-Agent，不携带任何个人信息。设置环境变量 `BB_SYNC_NO_UPDATE_CHECK=1` 可关闭该检查。

课程资料版权归香港中文大学（深圳）及各任课教师所有，**仅供个人学习使用，请勿二次分发**。使用本工具产生的一切后果由使用者自行承担。

## License

[MIT](LICENSE)
