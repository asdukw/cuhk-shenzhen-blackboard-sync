# bb-sync

**港中深（香港中文大学·深圳 / CUHK-Shenzhen）课程工具 CLI**

自动登录 `bb.cuhk.edu.cn` 增量同步课件、作业、公告与待办清单，并支持作业状态与成绩查询、作业代提交、经学校 VPN 查询 SIS 课程与操作购物车，以及一键完成 OCTE 评教。

*Blackboard sync, SIS lookup, and OCTE evaluation CLI for CUHK-Shenzhen students.*

[![CI](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/asdukw/cuhk-shenzhen-blackboard-sync)](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS-lightgrey)](#安装与快速开始)

> **适用边界**：仅适配香港中文大学（深圳）的 `bb.cuhk.edu.cn`、`vpn.cuhk.edu.cn` + `sis.cuhk.edu.cn` 与 `octe.cuhk.edu.cn`，三者共用本机钥匙串凭据与隔离浏览器登录态。其他学校请勿安装。支持 Windows 10/11（PowerShell）与 macOS（Intel / Apple Silicon，zsh / bash）。

## 核心功能

- **课件增量同步与本地保护**会按课程和作业编号归档。更新前再次检查本地修改，遇到批注冲突则保留原件并另存远端版本。仅在正文对应的版本可核实时跳过下载，部分大文件可能需要再次下载比对。详见[下载保护规则](docs/architecture.md#下载版本核验与本地修改保护)。
- **公告与待办汇总**会从 To Do、公告和 Content 正文提取任务，包括 VeriGuide 论文入口。结合 My Grades 和系统截止时间核对日期，冲突项置顶。扫描不全或范围缩小时保留原 `due.md`、勾选和手写笔记。
- **作业、成绩、SIS 与评教**：只读查询作业提交回执（`status`）与各课程成绩 / 总评（`grades`，支持配置权重估算、旧学期遗留行过滤与 Total 一致性提示，可选用 `--write` 写入本地 `grades.md`）、预览并代提交作业（`submit`，需显式 `--yes`）、经 VPN 查询 SIS 课程详情与操作购物车（`sis`，不执行最终 Enroll）、预览并完成 OCTE 评教（`cte`）。
- **面向脚本与 Agent**：结果走 stdout、诊断走 stderr，支持全局 `--json` 输出与语义化退出码，随包内置 `bb-sync` agent skill。

## 运行效果

`bb-sync run` 启动本机隔离浏览器后自动登录、打印课程与目录映射计划，跑完列出本轮新落盘文件与按优先级排序的待办明细：

![bb-sync run 的同步计划：登录成功后列出课程到本地目录的映射](docs/images/run-plan.png)

![bb-sync run 的汇总、新下载明细与待办明细](docs/images/run-summary.png)

## 安装与快速开始

需要 **Git** 和 **Chrome 或 Edge**（Windows 自带 Edge 可直接用）。推荐用 `uv` 安装，无需预先安装 Python。

### 1. 安装前置工具

Windows（PowerShell）：

```powershell
winget install --id Git.Git -e
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

macOS（先安装 [Homebrew](https://brew.sh/)）：

```bash
brew install git uv
brew install --cask google-chrome   # 已有 Chrome 或 Edge 可跳过
```

### 2. 安装 bb-sync

重开终端后执行（Windows / macOS 相同）：

```bash
uv tool install bb-sync
bb-sync doctor
```

<details>
<summary>其他安装方式（pip / 从 GitHub main 安装）</summary>

已有 Python 3.11+ 时可用 pip：

```bash
pip install --user bb-sync          # macOS 通常用 pip3；或用 pipx install bb-sync
```

跟随仓库最新 `main`：

```bash
uv tool install git+https://github.com/asdukw/cuhk-shenzhen-blackboard-sync
```

</details>

### 3. 登录并首次同步

```bash
bb-sync auth login      # 学号密码存入系统钥匙串，不写配置文件
bb-sync run --headed    # 首次同步显示窗口，方便观察登录或过验证
bb-sync run             # 之后后台静默运行，跑完自动关闭浏览器
```

默认下载到 `~/courses`（Windows 为 `C:\Users\<你>\courses`，macOS 为 `/Users/<你>/courses`）。修改默认目录：

```bash
bb-sync config set root "~/University/courses"
```

## 给 AI Agent 使用

`bb-sync` 内置标准 agent skill，方便 Codex、Claude Code 等 agent 安全调用本工具。首次运行普通 `bb-sync` 命令时会自动安装到 `~/.agents/skills/bb-sync`，也可手动安装或从 GitHub 安装：

```bash
bb-sync skill install
# 或通过 skills.sh 安装：
npx skills add asdukw/cuhk-shenzhen-blackboard-sync --skill bb-sync -g
```

脚本或 Agent 调用时在子命令前加全局 `--json`（完整 JSON 字段与退出码见 [docs/scripting.md](docs/scripting.md)）：

```bash
bb-sync --json course list
bb-sync --json run --dry-run
```

**自动化脚本请先检查 [`due_complete`](docs/scripting.md#待办扫描状态)。** `run` 和 `due` 在部分成功时也可能返回退出码 0。若 `due_complete` 为 `false`，本次待办仅供预览，切勿据此清空旧提醒。

## 常用命令速查

| 命令 | 作用 |
| --- | --- |
| `bb-sync run` | 增量同步课程附件与 `announcements.md`，核对后更新 `due.md`（支持 `--course` / `--include-retired` / `--dry-run` / `--root`） |
| `bb-sync due` | 只读扫描待办，不下载课件。可用 `--root` 单独保存某门课的清单 |
| `bb-sync course list` / `retire` / `unretire` | 列出课程（含 `[retired]` 状态）或管理已退役课程列表 |
| `bb-sync status` | 只读查询已提交 / 已评分 / 评分中的作业回执（`--all` 含未提交项） |
| `bb-sync grades` | 只读查询各课程成绩与 Total / Weighted Total 总评，可按 `config.yaml` 的 `weights` 估算加权分、默认隐藏旧学期遗留行（`--write` 写入课程目录的 `grades.md`，默认不写盘） |
| `bb-sync submit --url "<地址>" --file <文件>` | 预览作业提交计划（加 `--yes` 提交，`--resubmit --yes` 追加新 attempt） |
| `bb-sync sis course MDS5111 --term next` | 经 VPN 只读查询 SIS 课程详情 |
| `bb-sync sis cart` / `add <课号>` / `remove <课号>` | 查看或修改 SIS 选课购物车（不执行最终 Enroll） |
| `bb-sync cte --dry-run` | 预览 OCTE 评教作答（去掉 `--dry-run` 提交） |
| `bb-sync auth login` / `status` / `logout` | 管理钥匙串凭据 |
| `bb-sync config show` / `set` / `unset` / `edit` | 查看或修改配置 |
| `bb-sync skill install` / `status` / `update` | 管理随包 agent skill |
| `bb-sync browser status` / `stop` | 查看或关闭 `--keep-open` 保留的后台浏览器 |
| `bb-sync doctor` | 检查运行环境（`--skip-network` 跳过网络探测） |

各命令的详细流程、参数说明与 `due.md` 格式见 [docs/commands.md](docs/commands.md)，或直接运行 `bb-sync <子命令> --help`。

## 常见问题

- **只扫一门课为什么没写入 `due.md`？** 原清单还包含其他课程。恢复原范围，或用 `bb-sync due --course CSC5010 --root ./CSC5010-only` 单独生成。退役课程可用 `--include-retired` 临时包含。详见[待办保护](docs/commands.md#何时保留原清单)。
- **提示找不到 `bb-sync`**：执行 `uv tool update-shell` 后重开终端（pip 安装可用 `python -m bb_sync`）。
- **连不上 Blackboard**：校外无需校园 VPN；先跑 `bb-sync doctor` 检查网络，常见原因是本机代理无法转发 HTTPS，关掉代理重试。
- **登录失败或更换密码**：运行 `bb-sync auth login` 更新凭据，再用 `bb-sync run --headed` 重试。
- **切换账号 / 彻底退出登录**：先执行 `bb-sync auth logout` 与 `bb-sync browser stop`，再删除 `~/.bb-sync/.browser-profile/` 后重新 `auth login`。

更多问题欢迎[提交 Issue](https://github.com/asdukw/cuhk-shenzhen-blackboard-sync/issues)。

## 文档

- [docs/commands.md](docs/commands.md)：全部命令的详细用法、目录结构与操作边界
- [docs/config.md](docs/config.md)：配置文件、环境变量、目录映射与全部配置项
- [docs/scripting.md](docs/scripting.md)：`--json` 输出结构与退出码参考
- [docs/architecture.md](docs/architecture.md)：模块职责与实现约定（面向开发者）
- [docs/testing.md](docs/testing.md)：离线测试分层、隔离夹具与手工验证（面向开发者）
- [CONTRIBUTING.md](CONTRIBUTING.md)：开发流程、代码风格与发布步骤
- [CHANGELOG.md](CHANGELOG.md)：版本变更记录

## 免责声明与 License

本工具只读取账号本身有权访问的数据，凭据仅存于本机系统钥匙串，不上传第三方。命令成功结束后，仅在 stderr 为交互式终端且未启用 `--json` / `--quiet`、非 CI 环境时，每 24 小时最多检查一次 GitHub Releases 新版本（结果缓存于 `~/.bb-sync/update-check.json`，缓存过期后由后台线程异步刷新、不阻塞命令退出；仅发送 `User-Agent: bb-sync/<版本号>`，不含个人信息）。设置 `BB_SYNC_NO_UPDATE_CHECK=1`（或 `BB_SYNC_NO_UPDATE_NOTIFIER=1` / `NO_UPDATE_NOTIFIER=1`）可关闭。

课程资料版权归香港中文大学（深圳）及任课教师所有，**仅供个人学习使用，请勿二次分发**。使用本工具产生的后果由使用者自行承担。

本项目以 [MIT License](LICENSE) 开源。
