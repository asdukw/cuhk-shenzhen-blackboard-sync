---
name: bb-sync
description: 用于通过 bb-sync CLI 操作港中深站点：Blackboard（bb.cuhk.edu.cn）同步课程文件、整理公告与待办、查询作业提交状态、预览或提交带附件的作业；经 VPN 只读查询 SIS（sis.cuhk.edu.cn）课程信息；以及 OCTE（octe.cuhk.edu.cn）一键完成课程评教。用户提到 bb-sync、Blackboard、SIS、选课、课程信息、课程同步、due.md、提交作业、评教、CTE/OCTE 或 CSC 课程任务时使用。
---

# bb-sync

用 `bb-sync` 处理 `bb.cuhk.edu.cn` 的课程任务、`sis.cuhk.edu.cn` 的课程信息查询和 `octe.cuhk.edu.cn` 的评教。它复用本机已保存的 ADFS 凭据和隔离的 Chrome/Edge profile；不要把密码、cookie 或课程文件内容输出到聊天或日志。

## 先确认

- 环境不确定时先运行 `bb-sync doctor`。
- 脚本化读取一律用全局 `--json`，并先看退出码再看 stdout：

```shell
bb-sync --json <命令> ...
```

- stdout 只放结果，诊断在 stderr。`--json` 失败时 stdout 保持为空。

## 安全边界

- `run` / `due` 只写本地课程目录和 `due.md`，不改 Blackboard。
- `status` 是只读查询，不会提交或修改成绩。
- `sis course` 只读查询课程目录，不会选课、退课或修改 SIS 数据。
- `sis cart` 只读；`sis add` / `sis remove` 只改购物车，不会正式选课或退课。
- `submit` **默认只预览**。不带 `--yes` 不会上传；`--yes` 是不可逆提交，必须在用户明确确认目标作业和附件后才可以运行。
- `cte` 会直接提交评教问卷，提交后不能撤回；先跑 `--dry-run` 让用户核对背景题与满意度取值。
- 已有提交记录时 `submit` 默认会停止。只有用户明确确认“追加提交 / 重交”后才允许使用 `--resubmit`；仍须先预览，再由用户确认 `--yes`，不要擅自重交。
- 不要主动运行 `auth logout`、`browser stop` 或删除课程目录，除非用户明确要求。
- 不要让用户把密码贴进聊天；需要登录时让用户在终端运行 `bb-sync auth login`。

## 命令地图

| 目标 | 命令 |
| --- | --- |
| 同步全部课程 | `bb-sync run` |
| 只同步一门课 | `bb-sync run --course CSC5010` |
| 预览同步 | `bb-sync run --course CSC5010 --dry-run` |
| 指定本地目录 | `bb-sync run --root <目录>` |
| 生成待办 | `bb-sync due --course CSC5010` |
| 列出课程 | `bb-sync course list` |
| 查询 SIS 课程 | `bb-sync --json sis course MDS5111 --term next` |
| 查看 SIS 购物车 | `bb-sync --json sis cart` |
| 加入购物车 | `bb-sync --json sis add 1124` |
| 移出购物车 | `bb-sync --json sis remove 1124` |
| 查询提交状态 | `bb-sync --json status --course CSC5010` |
| 一键完成评教 | `bb-sync cte`（先 `--dry-run` 预览作答） |
| 包含未提交项 | `bb-sync status --course CSC5010 --all` |
| 预览提交 | `bb-sync submit --url "<作业页>" --file report.pdf` |
| 真正提交 | `bb-sync submit --url "<作业页>" --file report.pdf --yes` |
| 预览追加提交 | `bb-sync submit --url "<作业页>" --file revised.pdf --resubmit` |
| 真正追加提交 | `bb-sync submit --url "<作业页>" --file revised.pdf --resubmit --yes` |
| 查看登录状态 | `bb-sync auth status` |
| 录入 / 更新凭据 | `bb-sync auth login` |
| 环境体检 | `bb-sync doctor` |

`--headed` 用于首次登录、MFA 或观察页面；`--keep-open` 会保留后台浏览器，之后用 `bb-sync browser stop` 关闭。

## 常见工作流

### 同步一门课程

先预览，再实际同步：

```shell
bb-sync run --course CSC5010 --dry-run
bb-sync run --course CSC5010
```

`run` 会增量下载课件/作业/指导，并更新 `announcements.md` 与 `due.md`。不要删除用户已有的课程文件；`due.md` 的生成区由 `<!-- bb-sync:begin -->` / `<!-- bb-sync:end -->` 包住，手动区要保留。

### 看截止日期和待办

```shell
bb-sync --json due --course CSC5010
```

对 `run` 和 `due` 的 JSON 先检查 `due_complete` 和各课的 `due_coverage`，逐项核对 To Do、公告、Content、My Grades 和系统截止时间。分开报告评分列替代数 `columns_used`、详情实读数 `detail_pages` 和局部重试次数，留意 `column_notes` 的秒差和回读原因。若为 `false`，主动说明 `due_file_status` 对应的原因和需核对的课程。此时未更新 `due.md`，本次结果仅供预览，不据此清除旧提醒或断言没有待办。若因范围缩小而跳过写入，可恢复原课程范围，或用 `--root` 指定单独目录。

当 `todo_ok` 为假时，说明 `todo_error` 和受影响的课程。旧任务缺失时提示核对原课页面和旧清单，不要推断已经提交或撤下。遇到遮罩或无法识别的折叠按钮，请用户在 Blackboard 核对该组，不要代替用户确认弹窗。

查看 `content_rechecks`、`content_errors`、`announcement_rechecks` 和 `announcement_error` 中的旧任务缺失记录。多门课复查公告共用一次全局读取。复查后仍缺公告任务时提示用户核对原公告和旧清单，不能直接认定老师已撤回。同名评分记录只有一条带日期时，也要保留归属待核对提示，不要直接把该日期填给同名作业。单列 `unmatched_columns` 中未归属的截止时间和 `ambiguous_announcements` 中的公告标题，请用户核对。不要为缺少入口的评分列推断任务、擅自勾选旧任务或把一条归属不明的公告复制到多门课。

读取 `due` 的 `.items[]` 或 `run` 的 `.due_items[]`，保留 `title`、`kind`、`aliases`、`sources` 和 `source_url`。`kind` 包含 `task`、`assignment`、`quiz` 和 `exam`。即使读取完整，也要单列 `needs_review` 的项目，给出 `review_reasons`、交付步骤与要求。仅有 `due_window` 时保留区间，不能自行选一天作为个人截止日期。入口、勾选和日期已过均无法证明已交或未交。命令优先读取可靠的评分列，缺少证据时只读原生作业详情的截止栏。不得点击新建尝试或提交文件。先报告 `date_conflict` 的各方 `deadline_evidence`，不得选用某一个冲突值更新日历。无冲突时显示 `due_date` 与 `due_time`，缺少时刻时不能假定当天 23:59。

### 查询是否提交成功

```shell
bb-sync --json status --course CSC5010
```

默认只返回 `submitted` / `graded` / `grading` 项；加 `--all` 才包含 `upcoming`。关键字段：

- `status`：`submitted`（已提交）、`graded`（已评分）、`grading`（评分中）、`upcoming`（未提交）、`unknown`。
- `submitted_at`：`Review Submission History` 里的回执时间。
- `files`：该次提交的文件名。
- `content_id`：作业提交页的内部 ID。

如果状态是 `grading` 但仍有 `submitted_at` 和 `files`，说明提交已经存在，当前只是评分状态，不要据此判断“没交”。

### 查询 SIS 课程信息

```shell
bb-sync sis course MDS5111 --term next
bb-sync sis course MDS5111 MDS5112 --term 2026-27-2
bb-sync --json sis course MDS5111 --term 2026-27-2
```

命令自动登录 `vpn.cuhk.edu.cn`，经 ADFS 进入 SIS Class Search，再逐个打开教学班详情。`--term` 支持
`current`（默认，SIS 当前选中的学期）、`next`、`2026-27-2`、`2620` 或完整标签；`--career`
默认 `TPG`（授课型研究生）。输出含课程简介、学分、Grading basis、教学班、教师、时间地点、
容量、Waitlist 与选课限制。

SIS 只提供 Grading basis（Graded / Pass-Fail），不提供平时作业 / 期中 / 期末的权重；
不要把 Graded 写成具体考核占比。需要分项考核方式时，只能另查课程网站或课程大纲，并注明来源，
不要把往年或其他课程的权重当作本学期课程要求。

### 操作 SIS 购物车

```shell
bb-sync --json sis cart
bb-sync --json sis add 1124
bb-sync --json sis remove 1124
```

参数是 Class Nbr（课程详情里的 `Class Number`），不是课程代码。`add` 只把教学班放进购物车，
不会点 Enroll 正式选课；`remove` 只从购物车移除，不影响已正式选上的课。

先看 `message` 再判断结果：SIS 拒绝时（例如 `The class number entered is not valid for this term.`
或 `The last day to enroll has passed.`）会带上原文，此时 `count` 不变，不要报告成功。
购物车跟随当前开放选课的学期：非该学期的课号会被拒绝，选课窗口未开或已过截止时间也会被拒绝。
要加另一学期的课，先等对应学期开放选课，并用 `sis course` 确认 class number。

### 提交带附件的作业

`--file` 可重复，一次挂多个本地文件；不接受目录。先预览：

```shell
bb-sync submit --url "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_691169_1&course_id=_18482_1&mode=view" --file report.pdf --file code.zip
```

确认目标、文件名和大小无误，并且用户明确说“可以提交”后，再加 `--yes`：

```shell
bb-sync submit --url "<同上>" --file report.pdf --file code.zip --yes
```

也可以用 `--course _18482_1 --content _691169_1` 代替整条 URL。可选 `--comment "备注"`。命令只有在站点返回回执后才输出 `submitted: true`；点击后跳转超时只检查当前页。结果未知时先核对 Blackboard 提交历史与附件，禁止自动重试或改用 `--resubmit`。

已有提交时，默认不要重复提交。用户明确确认要重交且作业允许追加后，先加 `--resubmit` 预览，再在确认目标与附件无误后运行 `--resubmit --yes`。该流程会在回执页点击 `Start New` 创建新 attempt，并保留旧 attempt；它不是覆盖或删除历史提交。

### 完成 OCTE 评教

`cte` 复用同一个浏览器 profile（OCTE 与 Blackboard 共用 ADFS SSO），把所有待评教问卷提交掉；
满意度题 `q1-q18` 默认全选 `6`，背景题有内置默认值。**先预览，再让用户确认**：

```shell
bb-sync cte --dry-run
bb-sync cte --dry-run --course MDS5122
bb-sync cte
```

需要改背景题时传同名参数（`--school` / `--level` / `--year` / `--course-type` / `--gender` /
`--language` / `--attendance` / `--hours` / `--grade`），满意度档位用 `--satisfaction 5`。
正式提交前的提示只列出使用默认值或未匹配选项的背景参数名，不会暂停命令。
提交后用 `bb-sync --json cte --dry-run` 复查。若指定了课程，复查时沿用相同的 `--course`。
部分失败时 stdout 为空，按 stderr 的已完成和待核对班次核实。不要自动重试提交。

注意：`cte` 直接走 `/admin-api/cte/**` 接口，评教页面本身有反调试拦截，不要退回去用浏览器点页面；
提交不可撤回，多教师小班课（问卷含 `composite_list`）会先取 SIS 教师名单再逐人填。

## 故障排查

- 登录失败或需要 MFA：`bb-sync auth status`，再用 `bb-sync run --headed` 或 `bb-sync auth login`；
  SIS 查询可加 `--headed --keep-open` 观察 VPN / ADFS 页面。
- 浏览器状态异常：`bb-sync browser status` / `bb-sync browser stop`。
- 网络或代理异常：先 `bb-sync doctor`，不要盲目重装。
- 版本更新：`uv tool upgrade bb-sync`，然后运行 `bb-sync skill update` 更新这份技能。

## 技能自身

这份技能随 bb-sync 包分发，默认安装到 `~/.agents/skills/bb-sync`：

```shell
bb-sync skill install
bb-sync skill status
bb-sync skill update
```

首次运行普通 `bb-sync` 命令会自动安装这份技能；升级 bb-sync 后，普通命令会在下次运行时自动更新已安装且未被手改的技能，也可以手动运行 `skill install` / `skill update`。若技能目录被手动改过，更新会拒绝覆盖，除非用户明确同意加 `--force`。
