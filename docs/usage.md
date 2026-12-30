# 作业、选课与评教操作指南

首次使用请先完成[安装和登录](../README.md#安装)。以下示例适用于 Windows PowerShell 和 macOS zsh / bash。课程代码、编号和文件名仅作示例，请替换成自己的信息。

| 我想做什么 | 先运行这条命令 | 对学校系统的影响 |
| --- | --- | --- |
| [看成绩和提交回执](#查询提交状态) | `bb-sync status --all` | 只读 |
| [核对要交的附件](#提交作业) | `bb-sync submit --url "<作业提交页地址>" --file report.pdf` | 本地预览，`--yes` 才提交 |
| [找课程和教学班](#查询-sis-课程信息) | `bb-sync sis course MDS5111 --term next` | 只读 |
| [查看选课购物车](#管理购物车) | `bb-sync sis cart` | 查看时只读，`add` / `remove` 立即修改 |
| [检查待评问卷](#课程评教) | `bb-sync cte --dry-run` | **去掉 `--dry-run` 就提交** |

只需要下载课件或看截止时间时，使用 [`run` 和 `due`](due.md)。调用脚本前先阅读 [JSON 输出与退出码](scripting.md)。

[登录与浏览器](#登录与浏览器) · [安装和更新 Agent 技能](#给-agent-安装技能)

## 查询提交状态

```shell
bb-sync status
bb-sync status --course CSC5010 --course MDS5122
bb-sync status --course CSC5010 --all
```

默认查询所有课程，展示已提交（`submitted`）、已评分（`graded`）和评分中（`grading`）的项目。`--all` 还会列出未提交（`upcoming`）和未知（`unknown`）项。用 `--course` 缩小范围，`status` 不沿用同步配置的 `include`。

先看作业名称、截止时间和成绩，再核对「回执」时间与「文件」。项目显示「评分中」且有对应的回执和文件名，说明站点已收到该次提交。「最后活动」来自 My Grades，不能单独证明提交成功。若作业没有匹配到提交历史、文件名不符或有读取失败，请打开 Blackboard 的 **Review Submission History** 核对。

## 提交作业

适用于 Blackboard 原生作业的文件上传。VeriGuide 等外部入口请按课程要求在相应站点操作。

### 先在本地预览

打开 Blackboard 上具体作业的提交页，复制带 `course_id` 和 `content_id` 的完整地址。保留网址外的引号，避免终端把 `&` 解释成命令分隔符。切换到附件所在目录，或为每个文件提供完整路径。

```shell
bb-sync submit --url "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_202_1&course_id=_101_1&mode=view" --file report.pdf --file "source code.zip"
```

已知内部编号时，也可以用下列等价写法。两种写法选一种即可。

```shell
bb-sync submit --course _101_1 --content _202_1 --file report.pdf --file "source code.zip"
```

- `submit --course` 要填 Blackboard 内部课程 ID，如 `_101_1`。`run`、`due`、`status`、`course list` 和 `cte` 的 `--course` 要填课程代码，如 `CSC5010`。
- `--file` 至少提供一次，每次给一个文件。目录请先自行打包。可加 `--comment "Final submission"` 附上备注。
- 预览只校验链接或 ID 和本地文件，列出目标地址、提交方式、文件名和大小。它不会打开作业页验证标题、截止时间、剩余尝试次数或已有提交。请对照网页核实目标。

### 确认后提交

**以下操作会向 Blackboard 发送附件。** 确认课程、作业和附件无误后，在刚才核对过的同一条命令末尾加 `--yes`。例如，替换地址后，下面这条命令会提交两份附件。

```shell
bb-sync submit --url "<作业提交页地址>" --file report.pdf --file "source code.zip" --yes
```

已有提交时，普通提交会停止。若老师允许追加尝试，先预览修订文件。

```shell
bb-sync submit --url "<作业提交页地址>" --file revised.pdf --resubmit
```

确认后在这条预览命令末尾加 `--yes`，保留 `--resubmit`。有旧记录时程序使用 **Start New** 创建新的尝试，保留历史记录。还没有记录时会走首次提交流程。

**回执决定下一步。** 每次正式执行最多点击一次提交按钮。收到回执后，再用 `bb-sync status --course CSC5010` 核对。若断线、超时或结果未知，先查网页提交历史、回执时间和文件名，避免重复提交。不要让脚本自动重试。

## 查询 SIS 课程信息

程序通过 `vpn.cuhk.edu.cn` 登录学校 VPN，再经 ADFS 进入 `sis.cuhk.edu.cn` 的 Class Search。需要手动验证时，可在 SIS 命令后加 `--headed`。

```shell
bb-sync sis course MDS5111
bb-sync sis course MDS5111 MDS5112 --term next
bb-sync sis course MDS5111 --term 2026-27-2 --career TPG
bb-sync sis course CSC1001 --career UG
```

- 课程代码按空格分隔。`--term` 默认 `current`，即 SIS 当前选中的学期。`next` 指下一学期，也可传学年学期 `2026-27-2`、内部代码 `2620` 或完整标签 `"2026-27 Term 2"`。
- `--career` 默认 `TPG`（授课型研究生），可按培养层次选择 `UG`、`RPG` 等。
- 课程详情包括简介、学分、教材和评分方式。Grading basis 中的 Graded / Pass-Fail 只说明计分方式，作业、期中和期末的占比请查教学大纲。
- 比较教学班时，查看班次、教师、上课日期、时间地点、授课方式、容量、余量、候补和选课限制。记下目标班次的 **Class Nbr**，JSON 中对应 `sections[].class_number`。

## 管理购物车

先运行 `bb-sync sis cart`，确认当前购物车的学期和已有课程。课程查询的 `--term next` 不会切换购物车学期。

| 动作 | 示例 | 效果 |
| --- | --- | --- |
| 查看 | `bb-sync sis cart` | 列出学期和教学班 |
| 加入 | `bb-sync sis add 1124` | 立即尝试加入教学班 1124，不执行 Enroll |
| 移除 | `bb-sync sis remove 1124` | 立即尝试从购物车移除该班，不影响正式选课记录 |

请替换示例中的 Class Nbr，添加或移除后再查一次 `bb-sync sis cart`。若 SIS 提示本学期课号无效或已过截止时间，核对开放学期、教学班编号和选课窗口。即使命令正常结束，也要看站点提示和实际清单。正式选课和退课在 SIS 完成。

## 课程评教

**`bb-sync cte` 默认向 OCTE 提交所有待评问卷，无需 `--yes`，提交后不能撤回。** 请先预览，再按自己的真实评价调整。示例均保留了 `--dry-run`。

```shell
bb-sync cte --dry-run
bb-sync cte --dry-run --course MDS5122
bb-sync cte --dry-run --course MDS5122 --satisfaction 5 --school SDS --year "Year 2" --comment "The examples helped me understand the material."
```

`--course` 可重复，同一代码可能有多个班次。检查终端中每份问卷的课程、班次、教师和实际答案。普通满意度题共用同一个 `--satisfaction` 取值，通常为 1 至 6，默认 6。开放题 `--comment` 默认留空。

| 可调整的背景题 | 参数 |
| --- | --- |
| 学院、培养层次、年级、课程类别 | `--school`、`--level`、`--year`、`--course-type` |
| 性别、授课语言、该语言使用比例 | `--gender`、`--language`、`--attendance` |
| 每周课外投入时间、预期成绩 | `--hours`、`--grade` |

背景题有内置默认值。预设或输入与问卷选项不匹配时，程序可能选择首项或留空，警告不会阻止提交。工作量和难度追问题 `q12a`、`q14a` 的预设值都是 `1`（在相应问卷中分别表示工作量过多、难度过高），`--satisfaction` 不会覆盖它们。若需要逐题给出不同评价或预览与实际情况不符，请在 OCTE 网页填写。

确认所有答案和目标后，**只移除已核对命令中的 `--dry-run`**。保留课程筛选和其余参数。结束后用同样范围重新预览，检查是否仍有待评问卷。部分失败时请先查看已完成与待核对的班次，不要直接重跑全部提交。

## 登录与浏览器

- `bb-sync auth status` 查看脱敏账号和凭据来源。`bb-sync auth login` 在终端录入或更新凭据，不验证学校页面是否已登录。
- 默认使用独立的 Chrome / Edge 浏览器目录，登录状态可跨次保留。`--headed` 显示窗口，`--keep-open` 在命令结束后保留浏览器。如果要连续观察页面，可以运行 `bb-sync run --headed --keep-open --dry-run`。
- `bb-sync browser status` 查看实例。所有任务结束后，用 `bb-sync browser stop` 关闭保留的实例。关闭窗口不清除登录态。
- `bb-sync auth logout` 只删除系统钥匙串中的凭据。换账号前先确认浏览器已停止，将独立的 `~/.bb-sync/.browser-profile/` 移到自己保管的备份位置，再录入新账号并用有窗口预览核对课程。备份中可能包含有效的登录态，请勿共享。若设置了 `BB_SYNC_HOME`，请在该目录下找浏览器数据。不要移动日常浏览器的用户目录。

## 给 Agent 安装技能

随包的 [bb-sync 技能](../skills/bb-sync/SKILL.md) 提供命令用法、结果判读与提交确认规则。它需要本机已安装 bb-sync，并能使用已配置的学校账号。

```shell
bb-sync skill status
bb-sync skill install
bb-sync skill update
```

`status` 可在首次执行普通命令前检查安装状态。`install` 安装或更新，`update` 用于已安装的副本。默认位置为 `~/.agents/skills/bb-sync`。如果要安装到另一个技能根目录，使用 `bb-sync skill install --dir "~/.codex/skills"`，检查和更新时传相同的 `--dir`。

普通命令会尝试自动安装或更新默认位置中由 bb-sync 管理且未被手改的技能。手动修改过或不受管理的目录会受到保护。仅在确定可以覆盖本地内容时，才使用 `--force`。

例如，可以请助手“检查 CSC5010 的提交回执，告诉我最后一次提交的文件名”，或“比较下学期 MDS5111 和 MDS5112 的上课时间”。上传附件、追加尝试、修改购物车和提交评教前，请核对目标和操作范围。

[返回 README](../README.md) · [待办清单](due.md) · [配置](config.md) · [脚本](scripting.md)
