---
name: bb-sync
description: 用于通过 bb-sync CLI 操作港中深站点：Blackboard（bb.cuhk.edu.cn）同步课程文件、整理公告与待办、查询作业提交状态与成绩、预览或提交带附件的作业；经 VPN 只读查询 SIS（sis.cuhk.edu.cn）课程信息；以及 OCTE（octe.cuhk.edu.cn）一键完成课程评教。用户提到 bb-sync、Blackboard、SIS、选课、课程信息、课程同步、due.md、成绩、提交作业、评教、CTE/OCTE 或 CSC 课程任务时使用。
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
- `grades` 只读查询成绩与总评；默认不写盘，只有显式 `--write` 才写本地课程目录的 `grades.md`，不改 Blackboard。总评数值一律以页面 Total / Weighted Total 原值为准，配置权重估算与 Total 一致性提示都只是提示，不要据此改写或纠偏分数。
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
| 退役 / 恢复课程 | `bb-sync course retire CSC1001` / `bb-sync course unretire CSC1001` |
| 临时包含已退役课程 | `bb-sync run --include-retired`（`due` / `status` / `grades` 同理） |
| 查询 SIS 课程 | `bb-sync --json sis course MDS5111 --term next` |
| 查看 SIS 购物车 | `bb-sync --json sis cart` |
| 加入购物车 | `bb-sync --json sis add 1124` |
| 移出购物车 | `bb-sync --json sis remove 1124` |
| 查询提交状态 | `bb-sync --json status --course CSC5010` |
| 查询成绩与总评 | `bb-sync --json grades --course CSC5010` |
| 查看旧学期遗留行 | `bb-sync grades --course CSC5010 --include-stale` |
| 写入课程 grades.md | `bb-sync grades --write`（默认不写盘） |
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

`run` 增量下载课件、作业和指导材料，按配置保存 `announcements.md`，扫描完整后才更新 `due.md`。同名附件远端改版时，未修改的本地文件可正常更新。若本地也已修改，或没有历史记录且内容不同，将远端版本另存。保留已有课程文件和 `<!-- bb-sync:begin -->` 到 `<!-- bb-sync:end -->` 生成区外的手写笔记。

- 另查 `run.failed` 和实际文件路径。出现待核对副本时保留原件，告知用户检查两个版本。
- 课程目录冲突时不要删除或接管旧资料。即使只有 `.DS_Store` 也可能触发冲突，可为该课选择新的独立目录，避免跨课共用和嵌套。
- `stale_courses` 仅供参考。退役前请用户确认课程 ID 和纸质版等各项交付要求。相对日期和另起一句的待定说明可能遗漏，不自动退役。

### 看截止日期和待办

```shell
bb-sync --json due --course CSC5010
```

1. 对 `due` 和 `run`，先看退出码，再查 `due_complete`、`due_file_status` 和 `due_coverage`。即使退出码为 0，`due_complete=false` 也只代表本轮有预览，原清单未更新。主动告知原因、受影响课程和已读到的任务，不能据此清除旧提醒或断言没有待办。
2. `skipped_scope` 表示范围缩小。可恢复原范围，退役课程用 `--include-retired` 临时包含。单课清单可另用 `--root` 保存到私人目录。`skipped_incomplete` 时检查 `todo_error`、`announcement_error`、`content_errors`、`grades_error` 和 `detail_errors`。报告局部重试、目录与公告复查次数，以及评分列替代数 `columns_used` 和详情实读数 `detail_pages`。
3. 若有未归属的评分列 `unmatched_columns`、同名评分项、归属不明的公告 `ambiguous_announcements` 或旧任务缺失，请用户核对原页面。不要补猜对应作业、把公告复制到多门课或擅自勾选旧任务。遇到遮挡或不明确的折叠按钮，不代替用户确认弹窗。扫描只读原生作业截止栏，不进入 VeriGuide，不新建尝试或提交文件。
4. 读取 `due.items[]` 或 `run.due_items[]` 的 `title`、`kind`、`aliases`、`sources` 和 `source_url`。`kind` 包括 `task`、`assignment`、`quiz` 和 `exam`。优先报告 `date_conflict` 各方的 `deadline_evidence`，并结合 `column_notes` 解释详情回读和时刻差异。冲突未核实时不更新日历。即使扫描完整，也要列出 `needs_review` 项的 `review_reasons`、交付步骤及要求。说明考试变更 `event_changes` 的原日期、新日期或取消状态。
5. 无冲突时显示 `due_date` 和 `due_time`。缺少时刻时不要假定 23:59，只给出 `due_window` 时保留整个区间。日期已过、勾选或已有入口均不能判定已交或未交。如需核实，请查看提交回执。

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

### 查询成绩与总评

```shell
bb-sync --json grades --course CSC5010
bb-sync grades --course CSC5010 --write
```

成绩来自课程 My Grades 页面，按课程分组返回 `items` 与 `total` / `weighted_total`（无总评时为 `null`）。
关键字段：

- `items[]`：`title`、`grade`、`points_possible`、`weight`、`category`、`due_text`、`last_activity`、`status`、`published`、`feedback`，以及 `weight_category` / `weight_percent`（配置权重归因结果）和 `stale`（旧学期遗留行标记）。
- `published`：该项是否已公布；未公布或无分数的 `grade` 保持空串，终端与 Markdown 显示「未公布」或 `-` 占位。
- `total` / `weighted_total`：`title`、`grade`、`points_possible`、`weight`，永远是页面原值。
- 显式 `--write` 时检查退出码、`failed` 和目标课程列表，再逐课确认 `path` 非空且对应文件存在。磁盘满时退出码和 `failed` 都可能为 0。路径缺失时报告写入失败，保留旧记录。未指定 `--write` 时 `path` 为空。
- `weights_source` / `weights`：本次使用的权重来源（有配置时为 `config:<课程代码>`）与权重表、估算结果；`estimate.note` 明确写了这是估算、不是官方 Total。
- `hidden_stale`：默认隐藏的旧学期遗留 upcoming 行数；`--include-stale` 时为 0，这些行以 `stale: true` 出现。
- `total_mismatch` / `total_check`：页面 Total 与可见已评分项之和不一致时为 `true` / 非 `null`，只作提示，不改动 `total` 的值。

页面没有提供的权重 / 类别 / 反馈保持空串，不要臆造或把其他课程的权重套用过来；`--write` 只覆盖课程目录下的 `grades.md`，不会改动课件、公告或 `due.md`。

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

先看退出码再读 stdout：SIS 拒绝时（例如 `The class number entered is not valid for this term.`
或 `The last day to enroll has passed.`）命令以退出码 1 结束、stdout 为空，SIS 原文与中文建议输出到 stderr，
不要报告成功。操作被 SIS 接受时才输出 JSON（含 `message`、`hint`、`count`、`items`）。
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

也可以用 `--course _18482_1 --content _691169_1` 代替整条 URL。可选 `--comment "备注"`。命令只有在站点返回回执后才输出 `submitted: true`；等不到回执会报错，不要把它当成成功。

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
提交后用 `bb-sync --json cte --dry-run` 复查，`pending` 应为 `0`。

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
