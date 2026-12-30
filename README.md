# bb-sync

香港中文大学（深圳）学生用的命令行工具。运行一次 `bb-sync run`，把 Blackboard 课件、作业附件和实验资料按课程下载到电脑，公告存为每门课的 `announcements.md`，所有课程的截止时间汇总到一份可勾选的 `due.md`。

也可以查成绩与提交回执、上传作业、经学校 VPN 查询 SIS 课程及管理购物车，或预览和提交 OCTE 评教。仅适配港中深的 Blackboard、SIS 和 OCTE。

[![CI](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/asdukw/cuhk-shenzhen-blackboard-sync)](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS-lightgrey)](#安装)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[安装](#安装) · [首次同步](#首次使用) · [常用命令](#常用命令) · [待办清单](docs/due.md) · [作业、选课和评教](docs/usage.md) · [配置](docs/config.md) · [脚本](docs/scripting.md) · [故障排查](#遇到问题)

## 安装

支持 Windows 10/11 的 PowerShell 和 macOS 的 zsh / bash。准备好 **Git、uv 和 Chrome 或 Edge**。uv 会为 bb-sync 准备 Python 3.11+。已有浏览器即可使用，无需另装 Playwright 浏览器或 Node.js。

<details>
<summary>还没有 Git 或 uv？展开查看 Windows 和 macOS 的准备步骤</summary>

**Windows** 在 PowerShell 中安装 Git，按 [uv 安装指南](https://docs.astral.sh/uv/getting-started/installation/) 安装 uv。系统自带的 Edge 即可使用。

```powershell
winget install --id Git.Git -e
```

**macOS** 已安装 [Homebrew](https://brew.sh/) 时，在终端执行以下命令。已有 Chrome 或 Edge 可跳过第二行。

```bash
brew install git uv
brew install --cask google-chrome
```

安装后重新打开终端。

</details>

在终端安装并检查环境。下文未特别标明的命令适用于以上两种系统。

```shell
uv tool install bb-sync
bb-sync doctor
```

首次体检显示「凭据未配置」或「浏览器后端未运行」都正常。如果找不到 `bb-sync`，先执行 `uv tool update-shell`，重新打开终端后再试。

<details>
<summary>其他安装方式、源码运行与升级</summary>

- 已有 Python 3.11+ 时，也可用 `python -m pip install --user bb-sync`，macOS 将 `python` 换成 `python3`。若脚本目录不在 PATH 中，可用同一解释器执行 `python -m bb_sync --help`。
- 从 GitHub 默认分支安装可用 `uv tool install git+https://github.com/asdukw/cuhk-shenzhen-blackboard-sync`。
- 已有仓库时，在仓库根目录执行 `uv sync`，接着用 `uv run bb-sync --help`。下文命令前加 `uv run` 即可使用本地源码。全局安装的 `bb-sync` 可能与工作树代码不同，即使两者版本号相同。
- 通过 uv 安装的工具可用 `uv tool upgrade bb-sync` 升级，再用 `bb-sync --version` 查看版本。

</details>

## 首次使用

**1. 在终端录入学校账号。** 密码输入时不回显，保存在 Windows 凭据管理器或 macOS 钥匙串。换密码后重新执行这条命令。

```shell
bb-sync auth login
```

**2. 先预览。** 首次登录会打开学校登录页，按提示完成验证。检查终端显示的课程、目录和计划下载的文件。预览会访问 Blackboard，可能初始化配置和下载根目录，但不下载附件，也不更新公告和待办文件。

```shell
bb-sync run --headed --dry-run
```

**3. 确认目录后同步。** 默认在后台运行，结束后查看新增文件、失败项和待办汇总。以后直接重复这一步即可，已有文件会跳过。`run` 和 `due` 都不会向学校提交作业或评教。

```shell
bb-sync run
```

## 文件位置

新安装的内置根目录为 `~/courses`，即 Windows 的 `C:\Users\用户名\courses` 或 macOS 的 `/Users/用户名/courses`。**从仓库根目录运行时，会优先读取仓库的 `config.yaml`，其中设为 `~/workspace`。** 用 `bb-sync config path` 查看配置文件，用 `bb-sync config get root` 查看根目录设置。要[永久更改下载位置](docs/config.md)，可用 `bb-sync config set root "~/University/courses"`，默认也会更新用户配置。

下面以一门课程为例。`due.md` 位于根目录，只有读到公告的课程才会生成公告文件。

```text
courses/
├── CSC5010_AI/
│   ├── lectures/          课件、讲义等
│   ├── assignments/       作业说明和附件
│   ├── tutorials/         指导和实验资料
│   └── announcements.md
└── due.md
```

打开 `due.md`，把完成的任务从 `- [ ]` 改成 `- [x]`。程序会保留能确认归属的勾选。个人笔记请写在 `<!-- bb-sync:end -->` 之后。**打勾只记录本地进度**，核实交作业请查 `bb-sync status`。

<details>
<summary>查看同步计划和汇总截图（示例使用自定义目录）</summary>

![同步计划显示每门课的本地目录](docs/images/run-plan.png)

![同步汇总显示新增文件和待办明细](docs/images/run-summary.png)

</details>

## 常用命令

示例中的课程代码请换成自己在 `bb-sync course list` 中看到的代码。

| 想做什么 | 命令 | 结果 |
| --- | --- | --- |
| 查看课程与本地目录 | `bb-sync course list` | 列出课程，不下载 |
| 下载资料并更新待办 | `bb-sync run` | 增量同步配置范围内的课程 |
| 只同步指定课程 | `bb-sync run --course CSC5010 --course MDS5122` | `--course` 可重复 |
| 临时更改保存位置 | `bb-sync run --root "~/University"` | 只影响本次运行 |
| 只更新待办 | `bb-sync due` | 核对作业、测验和考试，不下载附件或写公告文件 |
| 看一门课的待办 | `bb-sync due --course CSC5010` | 范围缩小时保护原总清单 |
| 查询成绩和提交回执 | `bb-sync status --course CSC5010 --all` | 加 `--all` 也显示未提交和未知项 |
| 预览作业附件 | `bb-sync submit --url "<作业提交页地址>" --file report.pdf` | 本地预览，替换链接和文件名后使用 |
| 查下一学期的课 | `bb-sync sis course MDS5111 --term next` | 查看教学班、时间、余量和限制 |
| 看选课购物车 | `bb-sync sis cart` | 只读，显示当前购物车学期及教学班 |
| 预览评教答案 | `bb-sync cte --dry-run` | 查看待评问卷和预填答案 |

`run` 已包含 `due` 的扫描。如果只想预览待办和下载计划，用 `bb-sync run --dry-run`。扫描不完整或未覆盖原清单的课程时，程序只展示本次读到的待办，保留旧文件。详情见[待办核对与恢复](docs/due.md)。

### 会改变学校系统的操作

| 操作 | 执行前要确认 |
| --- | --- |
| [提交作业](docs/usage.md#提交作业) | `submit` 默认只预览。加 `--yes` 才上传并提交。追加一次提交另需 `--resubmit`。 |
| [更改 SIS 购物车](docs/usage.md#管理购物车) | `sis add` 和 `sis remove` 直接修改购物车。参数是教学班 Class Nbr。正式选课、退课仍需在 SIS 完成。 |
| [提交 OCTE 评教](docs/usage.md#课程评教) | **`cte` 不带 `--dry-run` 就直接提交**。省略 `--course` 会处理所有待评问卷。满意度默认 6，背景题有预设值，请先逐项核对。 |

### 脚本和 AI 助手

全局选项放在子命令前，例如 `bb-sync --json due`、`bb-sync --verbose run`、`bb-sync --quiet doctor --list`。脚本先检查退出码，再检查 `due_complete` 和 `due_file_status`。`--json` 只改变输出格式，命令原有的写入行为仍然有效。

例如，可以请助手“帮我查 CSC5010 的提交回执，列出最后一次提交的文件名”。首次执行普通命令时，程序会尝试将随包技能安装到 `~/.agents/skills/bb-sync`，后续自动更新未手改的版本。用 `bb-sync skill status` 查看状态，详见[技能管理](docs/usage.md#给-agent-安装技能)。

## 遇到问题

| 现象 | 下一步 |
| --- | --- |
| 无法登录，或需要手动验证 | `bb-sync auth status` 检查凭据，再运行 `bb-sync run --headed --dry-run`。 |
| 下载到了意料之外的目录 | 运行 `bb-sync config path` 和 `bb-sync config get root`，检查当前目录是否有配置文件。 |
| 课程筛选取消后提示 `include` 校验失败 | 若旧配置留有 `include: {}`，用 `bb-sync config unset include` [恢复默认范围](docs/config.md#恢复默认值)，再用 `bb-sync config get include` 核对。 |
| 终端有待办，文件却没更新 | 先看扫描警告，恢复原课程范围或修复读取失败后重跑。详见[写入保护](docs/due.md#为什么没有更新文件)。 |
| 浏览器异常或网络不通 | 先运行 `bb-sync doctor` 和 `bb-sync browser status`。`bb-sync doctor --skip-network` 可跳过 Blackboard 连通性检查。 |
| 不清楚某个参数 | `bb-sync --help` 查看命令列表，`bb-sync sis course --help` 查看具体用法。 |

仍有问题可[提交 Issue](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/issues)。请附上系统、版本、命令和脱敏后的报错，移除账号、登录信息、个人成绩和课程内容。

## 文档

如果在包索引页面阅读，可打开 [GitHub 文档目录](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/tree/main/docs) 浏览完整指南。

- [作业回执与提交、SIS、OCTE、浏览器和技能](docs/usage.md)
- [待办来源、时间冲突与勾选保留规则](docs/due.md)
- [配置文件、目录映射与课程过滤](docs/config.md)
- [脚本示例、JSON 字段与退出码](docs/scripting.md)
- [开发指南](CONTRIBUTING.md) · [架构](docs/architecture.md) · [测试](docs/testing.md) · [更新记录](CHANGELOG.md)

## 隐私与使用范围

工具使用独立的浏览器目录，通过学校账号访问 `bb.cuhk.edu.cn`、`vpn.cuhk.edu.cn`、`sis.cuhk.edu.cn` 和 `octe.cuhk.edu.cn`。请按学校规定使用，课程资料仅供个人学习。普通命令成功后可能访问 GitHub Releases 检查新版本，结果默认缓存 24 小时。设置 `BB_SYNC_NO_UPDATE_CHECK=1` 可关闭此检查。

## License

[MIT](LICENSE)
