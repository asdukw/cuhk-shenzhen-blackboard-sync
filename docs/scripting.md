# 在脚本 / CI 中使用 bb-sync

将全局选项 `--json` 放在子命令**前面**。脚本先看退出码，再解析标准输出，最后检查本次结果是否完整。

[快速试用](#快速试用) · [退出码](#退出码) · [命令字段](#各命令的-json-结构) · [待办扫描状态](#待办扫描状态) · [课程覆盖与复查](#课程覆盖与复查) · [待办条目](#待办条目) · [CI 示例](#ci-示例)

## 快速试用

在 PowerShell、zsh 或 bash 中运行下面的命令。它只列出检查项，无需登录，也不会执行网络检查。`--quiet` 同时关闭本次版本检查。

```shell
bb-sync --quiet --json doctor --list
```

结果如下，排版已压缩。

```json
{"checks":["python","git","browser","network","credentials","browser_backend"]}
```

访问课程前，先在终端按[首次使用步骤](../README.md)配置凭据，确保运行脚本的账号能读取本机钥匙串。

`run --dry-run` 会登录 Blackboard、统计预计下载的附件并预览待办，不会下载附件或改写课程文件。首次运行仍可能创建下载根目录、生成配置、安装技能或保存浏览器会话。

下面两段示例都会在扫描不完整或有附件处理失败时停止，避免将缺项误判成没有任务。退出码检查与解析分开执行，以便保留 bb-sync 的失败信息。

**Windows PowerShell**

```powershell
$output = bb-sync --json run --dry-run
if ($LASTEXITCODE -ne 0) {
    throw "bb-sync 预览失败，退出码 $LASTEXITCODE"
}
$plan = ($output -join "`n") | ConvertFrom-Json -ErrorAction Stop
if ($plan.due_complete -ne $true -or $plan.failed -ne 0) {
    throw "请核对扫描结果 $($plan.due_file_status)，附件失败 $($plan.failed) 项"
}
$plan | Select-Object would_download, due_file_status, review_count
```

**macOS zsh / bash**（需要 `jq`，保存为脚本执行）

```bash
plan=$(bb-sync --json run --dry-run) || exit "$?"
printf '%s\n' "$plan" | jq -e '
  if .due_complete == true and .failed == 0 then
    {would_download, due_file_status, review_count}
  else
    error("请核对扫描结果 \(.due_file_status)，附件失败 \(.failed) 项")
  end'
```

`would_download` 是本次预计下载数，`review_count` 是仍需人工核对的待办数。要真正更新清单，使用 `bb-sync --json due`（仅待办）或 `bb-sync --json run`（含文件和公告），并检查[待办扫描状态](#待办扫描状态)。

## 输出通道

| 通道 | 读取方式 |
| --- | --- |
| stdout | 接收非交互命令的 JSON 结果。成功时一般是一个 JSON 文档，可能跨多行。 |
| stderr | 查看进度、警告、错误与更新提示。不要用 `2>&1` 混入 JSON。 |

`--quiet` 隐藏普通日志，保留警告和错误。`--verbose` 用于排查问题。设置 `BB_SYNC_NO_UPDATE_CHECK=1` 可独立关闭版本检查。

### `--json`：机器可读输出

`--json` 只改变输出格式，**不会自动预览，也不会取消写入**。可先试用以下命令。`course list`、`status`、`sis course` 和 `cte --dry-run` 都需要访问学校站点。

```shell
bb-sync --json auth status
bb-sync --json course list
bb-sync --json status --all
bb-sync --json sis course MDS5111 --term next
bb-sync --json cte --dry-run
```

以下情况请单独处理。

- `config path` 始终返回纯文本路径。`--help` 和 `--version` 也返回文本。
- `auth login` 和缺少登录凭据时的交互提示会占用终端，可能混入 stdout。请先在终端录入凭据，避免在脚本里传密码。
- `config edit` 会启动编辑器。无人值守的程序应使用 `config get`、`config set` 或 `config unset`。
- 日志与 JSON 都可能包含课程内容、成绩、提交信息、本机路径等。不要把原始结果上传到公共构建日志。

## 退出码

| 退出码 | 含义 | 建议 |
| --- | --- | --- |
| 0 | 命令已完成 | 继续检查 `failed`、`due_complete` 等业务字段 |
| 1 | 通用错误或未捕获的异常 | 查看 stderr，留意已处理的问卷与 SIS 提示 |
| 2 | 命令行用法错误 | 用子命令的 `--help` 检查参数和顺序 |
| 3 | 登录或凭据失败 | 查看 `bb-sync auth status`，必要时在终端重新登录 |
| 4 | 配置文件问题 | 用 `bb-sync config path` 确认路径并检查配置 |
| 5 | 网络或读取失败 | 核对网络、代理和失败来源 |
| 6 | 目标不存在 | 核对课程、配置键、附件或购物车中的教学班号 |
| 7 | 运行环境异常 | 检查浏览器是否安装或中途关闭，运行 `bb-sync doctor` |
| 8 | 用户中断 | 若命令可能已写入站点，先核对实际结果 |

非交互业务命令通常在失败时留空 stdout 并将原因写入 stderr。`bb-sync --json doctor` 在必查项未通过时会先输出 `ok: false` 的完整体检报告，再以 7 退出。读取这份报告时先确认 stdout 非空。未配置凭据为可选检查项，`ok: true` 不能证明已经登录。

## 各命令的 JSON 结构

多数命令返回对象。`course list` 返回数组，`config get` 返回类型取决于键值。

### Blackboard

| 命令 | 结果字段及含义 |
| --- | --- |
| `course list` | 每项含 `id`、`code`、`title`、`folder`。`id` 为 Blackboard 内部课程 ID。 |
| `run` | `courses`、`downloaded`、`exists`、`would_download`、`empty`、`failed`、`files`、`due_items` 和共用扫描字段。`failed` 统计附件处理失败数。 |
| `due` | `path`、`courses`、`total`、`items`、`failed`、`announcement_failed` 和共用扫描字段。后两个计数分别表示 To Do 和公告异常的课程数。 |
| `status` | `courses`、`failed`、`total`、`items`。`failed` 统计 My Grades 读取失败的课程数，`total` 只统计筛选后返回的条目。 |
| `submit` | `course_id`、`content_id`、`url`、`files`、`resubmit`、`submitted`。正式提交成功后另有 `page_url`、`message`。 |

- `run.files[]` 仅列出本次新下载的文件，预览时为空。每项含 `course`、`category`、`name`（相对课程目录的路径）和 `path`（绝对路径）。`submit.files[]` 是本地文件路径字符串，`status.items[].files[]` 是回执里的文件名。
- `run` 和 `due` 都返回 `due_complete`、`due_file_status`、`content_failed`、`grades_failed`、`detail_failed`、`date_conflicts`、`review_count`、`due_coverage`。`run.due_items[]` 与 `due.items[]` 的[字段相同](#待办条目)。
- `status.items[]` 包含 `course_id`、`course_code`、`course_title`、`title`、`status`、`due_text`、`last_activity`、`grade`、`points_possible`、`content_id`、`submitted_at`、`files`。默认返回 `submitted`、`graded`、`grading`，加 `--all` 还会返回 `upcoming`、`unknown`。`grading` 表示正在评分，可用 `submitted_at` 和 `files` 核对已有提交。

### 提交结果未知

`submit` 不带 `--yes` 时只做本地预览，`submitted` 为 `false`，不会核实站点是否允许提交。`resubmit` 表示是否请求追加提交。已有提交时需先确认允许新尝试，再以 `--resubmit` 预览。

`submit --yes` 最多点击一次提交按钮。导航超时后只检查当前页面，收到新增回执才报告 `submitted: true`。没有回执或浏览器断线时，非零退出码无法说明站点是否已接收文件。脚本应停止并提示核对 Blackboard 提交历史，不要自动重试。

### SIS

| 命令 | 结果字段及含义 |
| --- | --- |
| `sis course` | `term` 和 `career` 各含 `code`、`label`。`courses[]` 含 `code`、`title`、`units`、`grading_basis`、`description`、`textbook`、`sections`。 |
| `sis cart` | `term` 为学期标签字符串，`count` 为条目数，`items` 为购物车条目。 |
| `sis add` / `sis remove` | 直接修改购物车，返回 `action`（`add` 或 `remove`）、`message`、`hint` 以及与 `sis cart` 相同的 `term`、`count`、`items`。 |

- `sections[]` 包含 `section`、`component`、`class_number`、`status`、`campus`、`instruction_mode`、`capacity`、`enrolled`、`available_seats`、`waitlist_capacity`、`waitlist_total`、`consent`、`meetings`。人数未知时可能为 `null`。`meetings[]` 含 `days_times`、`room`、`instructor`、`dates`。
- 购物车的 `items[]` 含 `course_code`、`title`、`section`、`component`、`class_number`、`days_times`、`room`、`instructor`、`units`、`status`。请用教学班的 `class_number` 字符串核对目标。
- `sis add` 识别出学期不匹配或已过截止时间时，退出码为 1，stdout 为空，拒绝原因和建议在 stderr。`sis remove` 找不到目标时退出码为 6。其他站点提示可能随成功响应返回，仍需核对 `message` 和 `items`，必要时重新运行 `bb-sync --json sis cart`。这两个命令均不会正式选课或退课。

### OCTE 部分失败

**`cte` 默认直接提交，预览必须带 `--dry-run`。**

成功时 `pending` 表示本次匹配到的问卷数，另有 `submitted`、`failed`、`dry_run`、`items`。每项含 `course` 和 `status`（`preview` 或 `submitted`）。没有匹配问卷时结果为 `{"pending":0,"submitted":0,"failed":0,"items":[]}`，省略 `dry_run`。

预览的实际答案显示在 stderr，`--quiet` 会隐藏它们。正式提交时，采用默认值或未匹配的背景字段只提示参数名。请先核对预览，避免将默认答案误当成个人选择。

部分失败时 stdout 为空。进入逐门处理后，stderr 会列出已完成和待核对的课程及班次，即使启用 `--quiet` 也可见。待核对的问卷可能已被站点接收，也可能尚未处理。先运行 `bb-sync --json cte --dry-run` 检查仍待评教的问卷，避免整批重试。

### 环境、凭据与配置

| 命令 | 结果字段及含义 |
| --- | --- |
| `doctor` | `ok` 与 `checks[]`。每项含 `label`、`ok`、`detail`、`hint`、`required`。`--skip-network` 跳过 Blackboard 连通性检查。 |
| `doctor --list` | `checks` 为检查项名称数组。 |
| `auth status` | `configured`、`source`、`account`。账号脱敏，未配置时后两项为 `null`。 |
| `auth logout` | `removed` 表示是否移除了保存的凭据。 |
| `browser status` | `running`、`browser`、`executable`、`mode`、`port`、`profile`。未运行时，除 `running` 为 `false` 外其余均为 `null`。 |
| `browser stop` | `stopped` 表示是否关闭了后台实例。 |
| `config show` / `config get` | 返回校验后的配置或指定键值，包含默认值与环境变量覆盖。查看 YAML 原文请用不带 `--json` 的 `config show`。 |
| `config set` / `config unset` | `path`、`action`、`key`。`set` 额外返回 `value` 原始字符串。同步用户级 `root` 时还有 `synced_path`。 |
| `config init` | `path`、`created`。已存在时不会覆盖，`created` 为 `false`。 |
| `skill status` | `name`、`path`、`installed`、`managed`、`state`、`installed_version`、`installed_hash`、`bundled_version`、`bundled_hash`、`files`（文件数）。 |
| `skill install` / `skill update` | 与 `skill status` 字段相同，额外返回 `action`（`installed` 或 `updated`）。 |

`config set` 和 `config unset` 在写入前校验修改后的文件，校验失败时退出 4，不写入。删除不存在的键退出 6。`bb-sync --json config unset include` 成功后，用 `bb-sync --json config get include` 读取生效值，默认返回字符串 `"all"`，环境变量仍可覆盖。详见[恢复默认值](config.md#恢复默认值)。

`skill status` 的 `state` 可以是 `missing`、`unmanaged`、`modified`、`outdated` 或 `up_to_date`。

## 待办扫描状态

`run` 和 `due` 部分成功时仍可返回退出码 0。先检查 `due_complete`，再使用本次结果更新日历或清除提醒。该字段用于判断清单能否安全更新，覆盖选课范围、To Do、公告、Content、My Grades 和原生作业的系统时间核对。超出 `max_depth` 的未读目录也会触发保护。正文识别依赖规则，无法保证识别所有措辞，也不读取 PDF、外站或提交回执。

| `due_file_status` | `due_complete` | `due.md` 的处理 |
| --- | --- | --- |
| `written` | `true` | 完整扫描后更新文件 |
| `unchanged` | `true` | 扫描完整，内容未变 |
| `dry_run` | `true` | 预览完整，仅统计 |
| `skipped_incomplete` | `false` | 来源异常、分组缺项或部分指定课程未找到，跳过写入 |
| `skipped_scope` | `false` | 本次范围没有覆盖原清单的课程，跳过写入 |

跳过写入时，`due` 的 `items` 和 `total` 仅供预览，`path` 可能指向旧文件或尚未创建的文件。预览发现缺项也优先返回跳过原因。

若 `run` 或 `due` 一门课程也没找到，会以 6 退出。若所有课程的 To Do、公告和 Content 都失败且没有任何可读条目，`due` 以 5 退出，stdout 为空。

## 课程覆盖与复查

`due_coverage` 按课程列出 `course_id`、`course`、`todo_ok`、`todo_error`、`announcement_ok`、`content_ok`、`content_pages`、`content_entries` 和 `content_errors`。另有 `grades_ok`、`grade_dates`、`grades_error`、`detail_ok`、`detail_pages`、`detail_dates` 和 `detail_errors`。`grade_dates` 只统计读到的截止记录。没有日期的评分行仍参与判重。课程号紧邻中文、标题带「提交入口」等情况也会按 Content 显示名核对。若对应多个候选，评分日期单列为 `needs_review`，不填入原生作业。详情页只计实际成功打开的页面，`detail_ok` 表示必要的详情读取没有失败。页面没有设置日期与页面未能读取分开统计。`content_failed`、`grades_failed`、`detail_failed` 分别统计对应来源异常的课程数。`review_count` 统计需人工核对的项目数，即使扫描完整也可能大于零。

课程列表、To Do、公告、课程菜单和目录会在页面初次渲染后观察至少两秒，期间记录已见条目。随后需要连续两次读到一致的有效快照，未确认网络空闲时需要连续三次。My Grades 和原生详情沿用原有连续快照检查。正文和子目录链接一起读取。门户会等待课程模块内可见的加载标记消失，忽略隐藏加载模板中的链接。To Do 和课程菜单通常共用一次主页导航。等菜单就绪时继续核对 To Do，内容不变时无需额外等待。若已见任务或时刻消失且未恢复，保留旧清单。两个 To Do 分区都没有记录时会额外观察空提示，避免过早写入空清单。若已见课程消失，或课程链接的 ID、标题持续不完整，列表读取失败，退出码为 5。观察窗口有限，仍可能漏掉更晚出现且没有加载标记的新条目。

### To Do 与成绩

- `todo_error` 在正常时为空字符串。对旧清单中未勾选且未过期或日期未知的纯 To Do 任务，按课程、原名和 To Do 原始日期逐条核对，再考虑等价名称和唯一的新作业入口。已勾选项、过期项和同名测验或考试不能替代作业。已有精确日期时，只有成绩页日期或交付区间不足以确认。任务或日期缺失、同日时刻精度降低时，复用本课 To Do 的一次局部重试，允许正常改期和同精度改时。
- 若评分列没有可按 ID 归属的日期，且成功读取的原生详情也没给出日期，同名的 My Grades 日期将单列并标为待核对。未勾选的独立评分项按课程、原评分名、日期、条数和时刻精度核实。复查后仍缺失时查看 `grades_error`。
- 带 Content ID 的待办按合并后的证据核对精确日期和同日时刻。若能定位到唯一的 To Do 或公告来源，缺项时先复查相应页面。仅剩正文区间、同日精度降低或旧冲突中的时刻丢失时，保留原文件。归属不明时以 `due_complete` 和 `due_file_status` 为准。
- 缺少 Content ID 的多来源作业按课程和规范化标题核对。曾有截止时间冲突时，各方的日期须能在同一项作业中核实。缺少来源时查看对应的 `todo_error`、`announcement_error` 或 `grades_error`。若复查后整项仍缺失、只剩独立的成绩行或无法核实原冲突，`due_complete` 为假。对于这类含公告的作业，`run` 会等该课核对通过才更新 `announcements.md`。
- 同轮轮询和复查同时核对原始行数、去重后的任务数及同日独立时刻。若复查找回旧项却丢失了首读的新项或时刻，预览保留该课的首读 To Do。复查仍有缺口时，`todo_ok` 和 `due_complete` 为假，`due_file_status` 为 `skipped_incomplete`，旧清单保持不变。

### 页面重试与内容目录

- `content_retries` 统计本课菜单和内容目录的额外访问次数，`page_retries` 统计本课 To Do、My Grades 和详情页的额外访问次数。全局公告页重试单独记日志。只读页面短暂失败后等待 500 毫秒，最多再读一次。认证、权限和限流错误不自动重试。
- `content_rechecks` 是因旧任务或评分列缺少入口、同一任务正文信息减少而额外复查整门课目录的次数，最多一次。与单页重试分开统计。`content_pages` 和 `content_entries` 只统计最终采用的快照。旧清单生成区未勾选且带内容 ID 的任务若消失、失去交付区间或时间原文、交付步骤或要求条数减少，复查仍有缺失时，`content_errors` 记录相关 ID，保留旧清单。确认老师确实精简了要求时，可用 `--root` 在新目录生成清单核对，或先备份旧清单再移除生成区中已撤下的内容。按交付方式分别核对单日、区间、明示年份和同日时刻精度。纸质版和电子版仅调换顺序、增加另一种交付或正常改期，可以更新。回读旧清单时，已在时间原文中核对过的分句不会因交付说明被截短而重复计入。丢失其中一种交付或降低日期精度时会复查。新发现的任务在复查时若仅剩标题、失去日期区间、交付步骤或要求，保留首读预览并阻止写回，不拼接两次结果。其他来源给出的日期在合并后核对，不把它当作原来正文中就有的日期。

### 公告复查

- `announcement_rechecks` 表示本课是否参与公告复查，取值为 0 或 1。旧清单中未勾选的公告任务消失或公告作业同日失去时刻，会触发一次全局复查。同一作业有多个公告截止时间时，按公告中的各个日期核对，其他来源的相同日期不能替代缺失的公告。复查时其他课程若返回新增或有变化的公告，也要核对并计次。各课共用该请求。旧版误用成绩发布时间的纯公告作业，仅当同日任务的单条摘录一致，且该时刻只出现在成绩发布说明中时，才自动去除误记的时刻。课程 ID、任务类型与规范化标题共同识别任务，同名事件还要核对场次。作业不受日期限制，测验和考试只保护到举行后第 7 天。
- `announcement_error` 记录公告核对失败的原因，正常时为空字符串。复查未能找回旧任务或时刻，或复查返回的本课公告丢失了首读已见的任务且不能确认取消或改期时，该课 `announcement_ok` 与全局 `due_complete` 均为假。预览沿用本课首读，不拼接两次快照。未触发复查的课程若第二次完全没有返回公告，保留已验证的首读。仅在原页面确认撤下后，才可勾选旧任务并重新同步。
- `ambiguous_announcements` 列出同时命中多门已选课的公告标题。候选课程的 `announcement_ok` 为假，明确归属的其他公告仍参与预览。`run` 保留受影响的旧公告文件。

### 评分列与截止时刻

- `columns_status` 为 `skipped`（没有原生入口、旧项缺失或 My Grades 日期等查询线索，或必要来源不完整）、`ok`（评分列已读全）、`inconsistent`（归属或数量异常）、`unavailable`（请求失败或无法确认单页完整）。
- `unmatched_columns` 保存复查仍未匹配原生入口的带日期评分列，每项含 `column_id`、`content_id` 和带时区的原始时间 `due_at`。非空时 `due_complete` 为假，不会猜测作业名称或通过未知 ID 访问详情。无内容 ID 的手工列和无日期列不计入。已匹配的确切日期冲突在回读详情后仍保留。
- 公告和 Content 仅解析当前截止分句中的时刻，排除开放时间、改期前的旧时刻和时区偏移。可以续读日期紧邻的独立时刻行，支持 `8 PM`、`8pm`、`晚上8点半`、`noon`、`正午` 等写法。单独写 `midnight` 或「午夜」时需确认日期边界。时刻含糊、格式异常或多个时刻冲突时，`due_time` 留空，`needs_review` 为真，详情见 `review_reasons` 和 `deadline_evidence`。原生作业此时不能由评分列替代详情。
- `column_dates` 统计评分列返回的日期数，`columns_used` 统计由评分列替代的详情页数。即使回读了详情，按内容 ID 唯一匹配的评分列仍可出现在 `deadline_evidence` 中，此时不计入替代页数。`column_notes` 保留回读原因和需复核的系统时间。接口失败会改用原生详情，必要详情也失败才会因此阻止写入。

## 待办条目

`due.items[]` 与 `run.due_items[]` 使用相同的条目结构。每项含 `course_id`、`course_code`、`course_title`、`title`、`kind`（`task` / `assignment` / `quiz` / `exam`）、`due_text` 和 `aliases`（别名数组）。

### 日期与来源

- `sources` 列出 `todo`、`announcement`、`content`、`grades`、`columns`、`detail` 中实际命中的来源。Content 项保留 `content_id`、`provider`（`content`、`blackboard`、`veriguide`）和父目录 `source_url`。
- `due_date` 是单个 ISO 日期或 `null`。只有交付区间时，`due_date` 为 `null`，`due_window` 含 ISO 日期 `start` 和 `end`。两端都没有写明年份时，区间还会带有 `year_inferred: true`。`content_due_text` 保留正文中的时间表述，便于核对具体时间、时区和相对期限。没有区间时 `due_window` 为 `null`。同一份正文同时给出单日和区间或多个不同区间时，正文不会指定统一的 `due_date` 或 `due_window`。请结合 `content_due_text`、`deliverables` 和 `review_reasons` 核对每一步。其他来源仍可能提供主日期。
- `due_time` 为 24 小时制 HH:MM 或 HH:MM:SS，缺失或有冲突时为 `null`。只比较共同精度，不推算未提供的时刻。按 BB 显示的本地时间记录。
- 评分列使用 `columns` 标识，`deadline_evidence[].text` 保留接口时间原文，日期与时刻转换为北京时间。接口整分值按分钟与页面比对。非整分值回读详情，同分钟可补回秒数，双方明确给出不同秒数时保留冲突。回读原因见 `column_notes`。
- 同日不同的交付时刻会分别保存在 `deadline_evidence` 中，冲突时不自动选时刻。纸质版和电子版分别列出期限后，改期未指明适用副本时，保留原期限和新日期证据。若仅有正文给出多个互相冲突的日期，`needs_review` 为真，`due_date` 为空。公告或正文改期若只写明新日期，旧时刻仍可能出现在原文中，不能从原文直接回填 `due_time`。
- 原文缺年且无明确发布日期作参考时，证据可带 `year_inferred: true`。同月同日只有一个明确年份时会校准日期，保留推断标记以追溯原文。若选中日期的所有证据均来自推断，清单会标明年份待核实。
- `exam` 和 `quiz` 的 `due_date` 是举行日。同名的 My Grades 截止日期另行归入交付记录。若两种日期不一致，请按 `review_reasons` 分别核实。此类关联本身不计入同一任务的截止时间冲突。
- `deadline_evidence` 保留每条日期的 `source`、`date`、`time`、`text`、`url`。来源有冲突时 `date_conflict` 为真，`date_conflicts` 统计这类条目。同一正文或同一公告来源有多天的交付候选且无其他来源佐证时，`due_date` 为空。跨来源冲突时 `due_date` 仅供展示排序，按 To Do、原生详情、评分列、My Grades、Content、公告的次序回退。须核对各来源后再设置日历。
- `deliverables`、`requirements`、`evidence` 分别保存交付步骤、要求与原文摘录。遇到区间、日期冲突或不明确的要求时，请结合 `needs_review` 和 `review_reasons` 回到来源核对。两条命令的 `submission_status` 均为 `unknown`。

### 完成状态与任务匹配

`due.md` 的生成区由 `<!-- bb-sync:begin -->` 和 `<!-- bb-sync:end -->` 包住。请将个人笔记和手写任务放在标记之外。生成区内可将 `- [ ]` 改为 `- [x]` 记录进度，实际提交回执请用 `status` 核对。

- Content 的勾选按课程 ID 与条目 ID 保留，各交付步骤还会比对步骤文本。没有内容 ID 的生成行按课程链接、日期、类型和标题精确匹配。单独列出的 `来源 · My Grades` 行只与独立评分记录匹配，不能把勾选转给同名作业。合并了评分信息的 To Do 仍按原任务匹配。标题比较保留符号和编号分隔，同一编号的 HW、Homework、Homework assignment、Assignment 等完整标题视为别名。完整项目阶段名中的罗马数字与对应阿拉伯数字可匹配，保留项目编号、阶段和交付物。旧行迁入 Content 时必须属于同一课程 ID，且名称、日期和候选归属都能核对。
- 旧的纯公告项目或未命名提交拆成更明确的条目时，先匹配已有名称。细分条目须在同课公告中保留原有摘录，才能替代消失的旧行。拆分前的勾选无法证明每项都已完成，需重新核对。
- 手写完成记录仅可匹配课程代码唯一、同日、同名的普通 To Do。缺少依据或候选不唯一时，新条目保持未勾选，可从 `needs_review` 与 `review_reasons` 查看原因。核对提示会保留到手动勾选或从清单移除该提示。请将清单保存在私人目录，避免公开课程内容。

### 测验与考试变更

- 同日的 To Do、测验和考试各自保留，不能仅凭编号或共同主题词认作同一件事。公告按场次匹配日期，再逐场应用 7 天回看限制。通用标题会附带明确的场次编号。同日不同编号分开勾选，完全重复的公告只计一次。
- 同一公告中，场次编号可写在日期之前或之后。多场并列且日期数与编号数一致时按顺序配对。成绩、报名、请假或复习的独立分句不提供举行日。补考单列。跨公告的改期和取消只覆盖发布日期更早、场次匹配的记录。
- 识别到变更时，课程的 `due_coverage` 记录包含 `event_changes` 数组，每项含 `kind`、`title`、`old_date`、`new_date`、`cancelled` 和原文摘录 `text`。日期未注明时为 `null`。若 `cancelled` 为假且 `new_date` 为空，需人工确认新安排。变更不计入待办总数。例如「原定 12 月 27 日的期末考试取消，改为 12 月 28 日举行」会记录一次改期，旧日期为 27 日，新日期为 28 日，`cancelled` 为假。其他活动的日期或尚未确定的候选日期不会作为这次改期的新日期。
- 同日同名的已勾选场次仍在列时，不能抵扣另一场未勾选的测验。仅当取消通知能唯一核对课程、类型、标题和原日期，且没有冲突时，才自动撤下对应旧行。其余缺失项仍会触发复查和写入保护。
- 公告是唯一来源时，交付要求仍可生成 `assignment`。缺少可靠名称的提交显示为「未命名提交」，保留 `deadline_evidence` 和 `review_reasons`，须先核实作业归属。

## CI 示例

公共 CI 可以在安装好 bb-sync 后验证命令行输出，无需学校账号、真实站点或浏览器。以下 GitHub Actions 步骤适用于已提供 Python 3 的 Windows 或 macOS 运行器。

```yaml
- name: 检查 bb-sync 的 JSON 输出
  shell: python
  run: |
    import json
    import subprocess

    result = subprocess.run(
        ["bb-sync", "--quiet", "--json", "doctor", "--list"],
        stdout=subprocess.PIPE,
        check=True,
    )
    checks = json.loads(result.stdout)["checks"]
    if "browser" not in checks:
        raise SystemExit("缺少浏览器检查项")
```

若需定时扫描课程，请在能访问个人钥匙串、学校站点和浏览器的私人环境中运行[同步预览脚本](#快速试用)。写入提醒前检查 `due_complete`，遇到 `date_conflict` 或 `needs_review` 时保留原有提醒，等待人工确认。不要把作业提交或评教放进自动重试任务。

## 相关

- [首次使用和常见操作](../README.md)
- [如何读懂待办文件](due.md) · [提交、SIS 和评教](usage.md)
- [配置项与目录选择](config.md)
- [项目测试](testing.md)
