---
name: bb-sync
description: 用 bb-sync CLI 处理香港中文大学（深圳）的课程任务。支持 Blackboard（bb.cuhk.edu.cn）课程文件同步、公告与待办整理、成绩和提交状态查询、附件预览与提交，经 VPN 查询 SIS（sis.cuhk.edu.cn）课程和管理购物车，以及 OCTE（octe.cuhk.edu.cn）课程评教。用户提到 bb-sync、Blackboard、SIS、选课、课程信息、课程同步、due.md、提交作业、评教、CTE/OCTE 或港中深 CSC 课程任务时使用。
---

# bb-sync

以下命令适用于 Windows PowerShell 和 macOS zsh / bash。课程代码、内部 ID、课号和文件名都是示例，执行前替换为用户的实际目标。

## 先确定操作范围

| 用户意图 | 起手命令 | 影响 |
| --- | --- | --- |
| 列出 Blackboard 课程 | `bb-sync --json course list` | 只读，返回课程 ID、代码、标题和本地文件夹 |
| 预览文件和待办 | `bb-sync --json run --dry-run` | 联网扫描，不下载附件、不写公告或待办 |
| 同步指定课程 | `bb-sync --json run --course CSC5010` | 写本地文件，不修改 Blackboard |
| 更新待办 | `bb-sync --json due` | 更新本地 `due.md`，不下载附件、不写公告归档 |
| 查成绩与提交回执 | `bb-sync --json status --course CSC5010 --all` | 只读，含未提交项 |
| 查下学期课程 | `bb-sync --json sis course MDS5111 --term next` | 只读，经学校 VPN 进入 SIS |
| 查购物车 | `bb-sync --json sis cart` | 只读，增删另用 `sis add` 或 `sis remove` |
| 预览作业提交 | `bb-sync --json submit --course _18482_1 --content _691169_1 --file report.pdf` | 只检查本地计划，加 `--yes` 才上传并提交 |
| 预览评教 | `bb-sync --json cte --dry-run --course MDS5122` | **去掉 `--dry-run` 就会直接提交** |

- `submit` 和 `cte` 的正式提交均不可撤回。先预览，向用户核对具体目标及内容，获得明确确认后才能提交。不要把查询、预览或修改草稿当作提交授权。
- 工具复用本机 ADFS 凭据和专用 Chrome / Edge 浏览器配置。不要将密码、Cookie 或课程文件内容输出到聊天或日志。让用户在自己的终端运行 `bb-sync auth login` 录入凭据，切勿让用户把密码粘贴到聊天中。
- 不要主动执行 `bb-sync auth logout`、`bb-sync browser stop` 或删除课程目录，除非用户明确要求。`auth logout` 只删除系统钥匙串里的凭据，`browser stop` 只关闭专用浏览器，两者都会保留浏览器中的登录态。

## 执行和读结果

环境不确定时先用 `bb-sync doctor`，跳过网络连通性检查可用 `bb-sync doctor --skip-network`。脚本化读取在子命令前加 `--json`，分开采集 stdout 和 stderr，先查退出码，再解读数据。

- stdout 是结果，stderr 是进度、警告和错误。命令失败时不要假设有可用 JSON。`bb-sync --json doctor` 体检未通过时仍可能返回 `ok: false` 和检查项。`bb-sync config path` 始终输出文本。
- 退出码为 0 仍需检查扫描范围、失败计数和实际写入结果。只报告已验证的变化，明确列出未核实的课程或班次。
- 运行目录会影响配置。先用 `bb-sync config path` 确认路径，当前目录的 `config.yaml` 优先于 `~/.bb-sync/config.yaml`。可显式传 `bb-sync --config "config.yaml" --json course list`。临时换输出目录用 `--root`。通过 `config set root` 修改目录时，默认还会同步到用户级配置。

## 课程资料和待办

```shell
bb-sync --json run --course CSC5010 --dry-run
bb-sync --json run --course CSC5010
bb-sync --json due --course CSC5010 --root "~/courses/CSC5010-only"
```

前两条分别是预览和实际同步。需要单课独立清单时才用第三条。`run` 和 `due` 默认使用配置中的 `include`，可重复传 `--course` 覆盖。预览同样可能初始化配置和根目录。`due` 没有 `--dry-run`，只想预览用 `run --dry-run`。

`run` 增量下载课件、作业和实验资料，按配置归档 `announcements.md`，同时整理待办。核对 `downloaded`、`exists`、`failed` 和 `files`，只将 `files` 中的条目报告为本轮新增。预览看 `would_download`。不要删除已有文件，保留 `due.md` 的 `<!-- bb-sync:begin -->` 和 `<!-- bb-sync:end -->` 之外的笔记和手写任务。

### 先检查清单是否可用

查看 `due_complete` 和 `due_file_status`。附件下载结果和待办是否写入要分别说明。

| `due_file_status` | 怎样处理 |
| --- | --- |
| `written` / `unchanged` | 扫描完整，分别表示清单已更新或内容未变 |
| `dry_run` | 扫描完整，只提供预览 |
| `skipped_scope` | 本次课程范围未覆盖旧清单，恢复原范围或另选 `--root` |
| `skipped_incomplete` | 来源异常或指定课程缺失，列出需核对的课程和原因 |

后两种情况 `due_complete` 为假，文件未更新。结果仅供预览，不据此清除旧提醒或断言没有待办。逐课查看 `due_coverage`。

- 检查 `todo_ok`、`announcement_ok`、`content_ok`、`grades_ok` 和 `detail_ok`。查看 `todo_error`、`announcement_error`、`content_errors`、`grades_error` 和 `detail_errors`。遇到遮罩或折叠组无法读取，提示核对原课页面，不代替用户确认弹窗。
- 结合 `content_rechecks`、`announcement_rechecks` 查看旧任务缺失情况。多门课的公告复查共用一次读取。复查仍缺项时提示核对原公告、课程页面及旧清单，不推断任务已提交或撤回，不擅自勾选旧任务。
- 分开报告评分列替代数 `columns_used`、详情实读数 `detail_pages` 和局部重试次数 `content_retries`、`page_retries`。留意 `column_notes` 中的秒差与回读原因。单列 `unmatched_columns` 和 `ambiguous_announcements`，不猜测缺失入口的任务，不把同一条归属不明的公告分配到多门课。同名评分项只有一条带日期时，保留归属待核对提示。

### 再解读日期和交付要求

从 `due` 结果的 `items` 或 `run` 结果的 `due_items` 读取课程、`title`、`kind`（`task`、`assignment`、`quiz`、`exam`）、`aliases`、`sources` 和 `source_url`。扫描核对 To Do、公告、Content、My Grades、评分列及必要的原生作业详情，不解析附件正文。只读核对时不得新建提交尝试或上传附件。

1. 优先列出 `date_conflict` 的各方 `deadline_evidence`，不得自行选一个日期更新日历。关注课程的 `event_changes` 中的考试和测验改期或取消。
2. 即使扫描完整，也单列 `needs_review` 的任务，说明 `review_reasons`、`deliverables` 和 `requirements`。
3. 无冲突时显示 `due_date` 和 `due_time`。时刻缺失不要补成 23:59。只有 `due_window` 时保留起止区间，不代选某天。待办里的 `submission_status` 始终为 `unknown`，入口、勾选和日期已过均不能证明是否提交。

## 作业状态与附件提交

`bb-sync --json status --course CSC5010` 默认显示已提交、已评分、评分中（`submitted`、`graded`、`grading`）。加 `--all` 还会显示未提交和未知（`upcoming`、`unknown`）。核对 `failed`、课程和 `items` 中的 `content_id`、`submitted_at`、`files`。评分中若已有提交历史回执及附件，说明已收到这次提交。查询缺项不能证明未交。

`submit` 只适用于 Blackboard 原生作业，不支持 VeriGuide。先预览，以下两种目标写法二选一。

```shell
bb-sync --json submit --url "https://bb.cuhk.edu.cn/webapps/assignment/uploadAssignment?content_id=_691169_1&course_id=_18482_1&mode=view" --file report.pdf --file code.zip
bb-sync --json submit --course _18482_1 --content _691169_1 --file report.pdf --file code.zip
```

- 此处 `--course` 需要 Blackboard 内部 ID。每个本地文件单独传 `--file`，不接受目录，可加 `--comment "备注"`。预览返回 `submitted: false`，不检查远端状态。核对目标、文件名、大小和备注，用户明确同意后才在原命令末尾加 `--yes`。
- 已有提交时普通提交会停止。只有用户明确要求追加提交或重交且作业允许追加，才能加 `--resubmit` 重新预览。确认追加模式、目标和附件后再用 `--resubmit --yes`。已有记录时会点击 `Start New` 创建新尝试，保留历史。
- 以站点回执及 `submitted: true` 判断成功。跳转超时后工具只检查当前页面。若结果未知，先核对提交历史和附件，禁止自动重试或改用 `--resubmit`。

## SIS 课程与购物车

```shell
bb-sync --json sis course MDS5111 MDS5112 --term 2026-27-2 --career TPG
bb-sync --json sis cart
```

命令经 `vpn.cuhk.edu.cn` 和 ADFS 登录 SIS。`--term` 支持 `current`（默认，SIS 当前选中学期）、`next`、`2026-27-2`、`2620` 或完整学期标签。`--career` 默认 `TPG`，可指定 `UG` 或 `RPG`。课程结果含简介、学分、教学班、教师、时间地点、余量、候补和选课限制。Grading basis 只说明评分方式。考核占比要另查该学期课程网站或大纲并注明来源，不要套用往年或其他课程的信息。

用户要求修改购物车时，先核对当前开放学期和教学班的 `class_number`（Class Nbr）。`bb-sync --json sis add 1124` 加入购物车，`bb-sync --json sis remove 1124` 移出购物车。两者直接改购物车，不正式选课或退课。查询时传的 `--term` 不改变购物车学期。

若加入时识别到学期不符或已过截止，命令以非零退出码结束，查看 stderr 的学校提示及中文建议。即使退出码为 0，也要核对 `message` 及 `items` 中的课号，必要时重查购物车。不要单凭 `count` 或退出码报告成功。

## OCTE 评教

**必须先预览，等用户确认课程、班次和实际答案后才提交。** 不传 `--course` 会处理所有待评问卷，传课程代码会选择该课所有匹配班次，可重复指定课程。

```shell
bb-sync --json cte --dry-run --course MDS5122 --satisfaction 5
```

- 从 stderr 核对逐题答案，预览时不要加 `--quiet`。JSON 只给汇总和班次状态。满意度档位为 1–6，默认统一选 6。工作量、难度和背景题另有预设，不能把预设视作用户意愿。
- 可调整 `--school`、`--level`、`--year`、`--course-type`、`--gender`、`--language`、`--attendance`、`--hours`、`--grade` 和 `--comment`。背景值未匹配时可能选首项或留空，正式提交时的提示不会暂停执行。多教师问卷由工具读取教师名单，使用 CLI 处理，不要另行点击网页提交。
- 用户确认后只移除原命令的 `--dry-run`。没有 `--yes` 确认步骤。`pending` 是本次选中的问卷数，提交后用原预览命令复查剩余数量。部分失败时 stdout 为空，按 stderr 列出的已完成和待核对班次核实，不要自动重试。

## 排查和维护

- 用 `bb-sync --json auth status` 核对凭据是否已配置。登录验证可用 `bb-sync run --dry-run --headed`，SIS 查询也支持 `--headed`。需要保留窗口时再加 `--keep-open`。用 `bb-sync --json browser status` 查看后台实例。网络或代理异常先检查 `bb-sync doctor` 的结果。
- 随包技能默认安装到 `~/.agents/skills/bb-sync`。普通命令首次运行会尝试安装，以后自动更新未手改的版本。`bb-sync skill status` 只核对状态。手动安装用 `bb-sync skill install`，若通过 uv 安装，用 `uv tool upgrade bb-sync` 升级工具后可用 `bb-sync skill update`。已有手改或非托管目录时，只有用户明确同意覆盖才可用 `--force`。
