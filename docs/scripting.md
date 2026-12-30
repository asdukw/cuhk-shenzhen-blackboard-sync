# 在脚本 / CI 中使用 bb-sync

bb-sync 按 Unix CLI 惯例严格分流输出：**结果走 stdout，诊断走 stderr**。
这让它可以安全地接进管道、被脚本捕获。

## 输出通道

| 通道 | 内容 | 例子 |
| --- | --- | --- |
| stdout | 命令的「数据结果」 | `bb-sync course list \| jq '.[].code'` |
| stderr | 日志 / 进度 / 警告 / 错误 | 人读，或用 `2>/dev/null` 丢弃 |

> 自动更新检查的提示也走 stderr，不会污染 stdout；`--quiet` 下会跳过检查。

彩色只在交互式终端里启用：stdout 被重定向、终端不支持颜色、设置了 `NO_COLOR`
（任意非空值）或加了 `--json` 时都会自动关闭。所以 `bb-sync run 2>&1 | tee log.txt`
这类管道里拿到的是纯文本，stdout 的 JSON 更是永远不含转义序列。

## `--json`：机器可读输出

`--json` 是**全局选项**，位置在子命令之前：

```bash
bb-sync --json <命令> [参数...]
```

加 `--json` 后，stdout 上**有且仅有一个 JSON 文档**（无日志混入），可直接交给
`jq` / `python -m json.tool` 解析：

```bash
bb-sync --json course list | jq '.[].code'
bb-sync --json run --dry-run | jq '.would_download'
bb-sync --json auth status  | jq -r '.account'
bb-sync --json doctor       | jq '.ok'
```

### 各命令的 JSON 结构

| 命令 | stdout 的 JSON |
| --- | --- |
| `course list` | 数组：`[{"id","code","title","folder"}, ...]` |
| `run` | 对象：`{"downloaded","exists","would_download","empty","failed","courses","files","due_complete","due_file_status","content_failed","grades_failed","detail_failed","date_conflicts","due_coverage","review_count","due_items"}`；`files` 是本次**真正新落盘**的文件（dry-run 时为空），元素为 `{"course","category","name","path"}`——`name` 相对课程目录、`path` 为绝对路径 |
| `due` | 对象：`{"path","total","failed","announcement_failed","courses","items","due_complete","due_file_status","content_failed","grades_failed","detail_failed","date_conflicts","due_coverage","review_count"}`；`items` 含课程、标题、类型（`task` / `assignment` / `quiz` / `exam`）、ISO 日期与 `aliases`（来源分歧时公告里的另一种叫法，否则为空数组） |
| `submit` | 对象：`{"course_id","content_id","url","files","resubmit","submitted","page_url","message"}`；`resubmit` 表示是否启用 Start New 追加提交流程；预览（未加 `--yes`）时 `submitted` 为 `false`，真正提交成功后才为 `true` |
| `status` | 对象：`{"courses","failed","total","items"}`；`items` 含 `course_id`、`course_code`、`title`、`status`（`submitted` / `graded` / `grading` / `upcoming` / `unknown`）、`due_text`、`last_activity`、`grade`、`points_possible`、`content_id`、`submitted_at`、`files`。默认省略 `upcoming`，加 `--all` 才包含 |
| `cte` | `{"pending","submitted","failed","dry_run","items"}`。`items` 包含 `course` 和 `status`（`preview` 或 `submitted`）。无匹配问卷时沿用 `{"pending":0,"submitted":0,"failed":0,"items":[]}` |
| `sis course` | 对象：`{"term":{"code","label"},"career":{"code","label"},"courses"}`；每门课含 `code`、`title`、`units`、`grading_basis`、`description`、`textbook`、`sections`；每个教学班含 `section`、`component`、`class_number`、`status`、`campus`、`instruction_mode`、`capacity`、`enrolled`、`available_seats`、`waitlist_capacity`、`waitlist_total`、`consent`、`meetings`（`days_times` / `room` / `instructor` / `dates`） |
| `sis cart` | 对象：`{"term","count","items"}`；`items` 每项含 `course_code`、`title`、`section`、`class_number`、`days_times`、`room`、`instructor`、`units`、`status` |
| `sis add` / `sis remove` | 对象：`{"action","term","message","hint","count","items"}`；`action` 为 `add` / `remove`，`message` 是 SIS 的提示或拒绝原因，`hint` 是中文可操作建议，`items` 结构同 `sis cart`。SIS 拒绝时命令以退出码 1 结束、stdout 为空，`message` 与 `hint` 走 stderr |
| `skill install` / `skill update` | 对象：`{"action","name","path","installed","managed","state","installed_version","installed_hash","bundled_version","bundled_hash","files"}`；`action` 为 `installed` 或 `updated` |
| `skill status` | 对象：`{"name","path","installed","managed","state","installed_version","installed_hash","bundled_version","bundled_hash","files"}`；`state` 为 `missing` / `unmanaged` / `modified` / `outdated` / `up_to_date` |
| `doctor` | 对象：`{"ok": bool, "checks": [{"label","ok","detail","hint","required"}]}` |
| `doctor --list` | 对象：`{"checks": ["python","git", ...]}` |
| `auth status` | 对象：`{"configured","source","account"}`（account 已脱敏） |
| `config show` | 对象：整份配置（等价于解析后的 config.yaml） |
| `config get <key>` | 该项的值（标量 / 列表 / 对象，视键而定） |
| `config set/unset` | 对象：`{"path","action","key","value"?,"synced_path"?}`（同步 root 时有 `synced_path`） |
| `config init` | 对象：`{"path","created": bool}` |
| `config path` | 纯文本路径（此命令恒为文本，不带 JSON 包装） |

### 提交结果未知

`submit --yes` 最多点击一次提交按钮。导航超时后只检查当前页面，收到新增回执才报告成功。没有回执或浏览器断线时，非零退出码无法说明站点是否已接收文件。脚本应停止并提示核对 Blackboard 提交历史，不要自动重试。

### OCTE 部分失败

`bb-sync --json cte` 只在成功时输出 JSON。旧脚本如果在部分失败时读取 stdout 中的 `items`，需改为先检查退出码。
失败时 stdout 为空。进入逐门处理后，stderr 会列出已完成和待核对的课程及班次，包括使用 `--quiet` 的情况。
待核对的问卷可能已经被站点接收，也可能尚未处理。先运行 `bb-sync --json cte --dry-run` 查看尚待评教的问卷，避免整批重试。

正式提交时，stderr 只列出使用默认背景值或未匹配选项的参数名。预览会在 stderr 展示实际答案，保存日志时请注意个人信息。

### 待办扫描状态

`run` 和 `due` 部分成功时仍可返回退出码 0。先检查 `due_complete`，再使用本次结果更新日历或清除提醒。该字段用于判断清单能否安全更新，覆盖选课范围、To Do、公告、Content、My Grades 和原生作业的系统时间核对。超出 `max_depth` 的未读目录也会触发保护。正文识别依赖规则，无法保证识别所有措辞，也不读取 PDF、外站或提交回执。

| `due_file_status` | `due_complete` | `due.md` 的处理 |
| --- | --- | --- |
| `written` | `true` | 完整扫描后更新文件 |
| `unchanged` | `true` | 扫描完整，内容未变 |
| `dry_run` | `true` | 预览完整，仅统计 |
| `skipped_incomplete` | `false` | 来源异常、分组缺项或指定课程未找到，跳过写入 |
| `skipped_scope` | `false` | 本次范围没有覆盖原清单的课程，跳过写入 |

跳过写入时，`due` 的 `items` 和 `total` 仅供预览，`path` 可能指向旧文件或尚未创建的文件。预览发现缺项也优先返回跳过原因。`run.failed` 仍统计附件失败数，`due.failed` 和 `due.announcement_failed` 分别统计 To Do 与公告异常的课程数。若所有课程的 To Do、公告和 Content 都失败且没有任何可读条目，`due` 以 5 退出，stdout 为空。

`due_coverage` 按课程列出 `course_id`、`course`、`todo_ok`、`todo_error`、`announcement_ok`、`content_ok`、`content_pages`、`content_entries` 和 `content_errors`。另有 `grades_ok`、`grade_dates`、`grades_error`、`detail_ok`、`detail_pages`、`detail_dates` 和 `detail_errors`。`grade_dates` 只统计读到的截止记录。没有日期的评分行仍参与判重。课程号紧邻中文、标题带「提交入口」等情况也会按 Content 显示名核对。若对应多个候选，评分日期单列为 `needs_review`，不填入原生作业。详情页只计实际成功打开的页面，`detail_ok` 表示必要的详情读取没有失败。页面没有设置日期与页面未能读取分开统计。`content_failed`、`grades_failed`、`detail_failed` 分别统计对应来源异常的课程数。`review_count` 统计需人工核对的项目数，即使扫描完整也可能大于零。

课程列表、To Do、公告、课程菜单和目录会在页面初次渲染后观察至少两秒，期间记录已见条目。随后需要连续两次读到一致的有效快照，未确认网络空闲时需要连续三次。My Grades 和原生详情沿用原有连续快照检查。正文和子目录链接一起读取。门户会等待课程模块内可见的加载标记消失，忽略隐藏加载模板中的链接。To Do 和课程菜单通常共用一次主页导航。等菜单就绪时继续核对 To Do，内容不变时无需额外等待。若已见任务或时刻消失且未恢复，保留旧清单。两个 To Do 分区都没有记录时会额外观察空提示，避免过早写入空清单。若已见课程消失，或课程链接的 ID、标题持续不完整，列表读取失败，退出码为 5。观察窗口有限，仍可能漏掉更晚出现且没有加载标记的新条目。

以下是各门课程的 `due_coverage` 扩展字段。

- `todo_error` 在正常时为空字符串。对旧清单中未勾选且未过期或日期未知的纯 To Do 任务，按课程、原名和 To Do 原始日期逐条核对，再考虑等价名称和唯一的新作业入口。已勾选项、过期项和同名测验或考试不能替代作业。已有精确日期时，只有成绩页日期或交付区间不足以确认。任务或日期缺失、同日时刻精度降低时，复用本课 To Do 的一次局部重试，允许正常改期和同精度改时。
- 若评分列没有可按 ID 归属的日期，且成功读取的原生详情也没给出日期，同名的 My Grades 日期将单列并标为待核对。未勾选的独立评分项按课程、原评分名、日期、条数和时刻精度核实。复查后仍缺失时查看 `grades_error`。
- 带 Content ID 的待办按合并后的证据核对精确日期和同日时刻。若能定位到唯一的 To Do 或公告来源，缺项时先复查相应页面。仅剩正文区间、同日精度降低或旧冲突中的时刻丢失时，保留原文件。归属不明时以 `due_complete` 和 `due_file_status` 为准。
- 缺少 Content ID 的多来源作业按课程和规范化标题核对。曾有截止时间冲突时，各方的日期须能在同一项作业中核实。缺少来源时查看对应的 `todo_error`、`announcement_error` 或 `grades_error`。若复查后整项仍缺失、只剩独立的成绩行或无法核实原冲突，`due_complete` 为假。对于这类含公告的作业，`run` 会等该课核对通过才更新 `announcements.md`。
- 同轮轮询和复查同时核对原始行数、去重后的任务数及同日独立时刻。若复查找回旧项却丢失了首读的新项或时刻，预览保留该课的首读 To Do。复查仍有缺口时，`todo_ok` 和 `due_complete` 为假，`due_file_status` 为 `skipped_incomplete`，旧清单保持不变。
- `content_retries` 统计本课菜单和内容目录的额外访问次数，`page_retries` 统计本课 To Do、My Grades 和详情页的额外访问次数。全局公告页重试单独记日志。只读页面短暂失败后等待 500 毫秒，最多再读一次。认证、权限和限流错误不自动重试。
- `content_rechecks` 是因旧任务或评分列缺少入口、同一任务正文信息减少而额外复查整门课目录的次数，最多一次。与单页重试分开统计。`content_pages` 和 `content_entries` 只统计最终采用的快照。旧清单生成区未勾选且带内容 ID 的任务若消失、失去交付区间或时间原文、交付步骤或要求条数减少，复查仍有缺失时，`content_errors` 记录相关 ID，保留旧清单。确认老师确实精简了要求时，可用 `--root` 在新目录生成清单核对，或先备份旧清单再移除生成区中已撤下的内容。按交付方式分别核对单日、区间、明示年份和同日时刻精度。纸质版和电子版仅调换顺序、增加另一种交付或正常改期，可以更新。回读旧清单时，已在时间原文中核对过的分句不会因交付说明被截短而重复计入。丢失其中一种交付或降低日期精度时会复查。新发现的任务在复查时若仅剩标题、失去日期区间、交付步骤或要求，保留首读预览并阻止写回，不拼接两次结果。其他来源给出的日期在合并后核对，不把它当作原来正文中就有的日期。
- `announcement_rechecks` 表示本课是否参与公告复查，取值为 0 或 1。旧清单中未勾选的公告任务消失或公告作业同日失去时刻，会触发一次全局复查。同一作业有多个公告截止时间时，按公告中的各个日期核对，其他来源的相同日期不能替代缺失的公告。复查时其他课程若返回新增或有变化的公告，也要核对并计次。各课共用该请求。旧版误用成绩发布时间的纯公告作业，仅当同日任务的单条摘录一致，且该时刻只出现在成绩发布说明中时，才自动去除误记的时刻。课程 ID、任务类型与规范化标题共同识别任务，同名事件还要核对场次。作业不受日期限制，测验和考试只保护到举行后第 7 天。
- `announcement_error` 记录公告核对失败的原因，正常时为空字符串。复查未能找回旧任务或时刻，或复查返回的本课公告丢失了首读已见的任务且不能确认取消或改期时，该课 `announcement_ok` 与全局 `due_complete` 均为假。预览沿用本课首读，不拼接两次快照。未触发复查的课程若第二次完全没有返回公告，保留已验证的首读。仅在原页面确认撤下后，才可勾选旧任务并重新同步。
- `ambiguous_announcements` 列出同时命中多门已选课的公告标题。候选课程的 `announcement_ok` 为假，明确归属的其他公告仍参与预览。`run` 保留受影响的旧公告文件。
- `columns_status` 为 `skipped`（没有原生入口、旧项缺失或 My Grades 日期等查询线索，或必要来源不完整）、`ok`（评分列已读全）、`inconsistent`（归属或数量异常）、`unavailable`（请求失败或无法确认单页完整）。
- `unmatched_columns` 保存复查仍未匹配原生入口的带日期评分列，每项含 `column_id`、`content_id` 和带时区的原始时间 `due_at`。非空时 `due_complete` 为假，不会猜测作业名称或通过未知 ID 访问详情。无内容 ID 的手工列和无日期列不计入。已匹配的确切日期冲突在回读详情后仍保留。
- 公告和 Content 仅解析当前截止分句中的时刻，排除开放时间、改期前的旧时刻和时区偏移。可以续读日期紧邻的独立时刻行，支持 `8 PM`、`8pm`、`晚上8点半`、`noon`、`正午` 等写法。单独写 `midnight` 或「午夜」时需确认日期边界。时刻含糊、格式异常或多个时刻冲突时，`due_time` 留空，`needs_review` 为真，详情见 `review_reasons` 和 `deadline_evidence`。原生作业此时不能由评分列替代详情。
- `column_dates` 统计评分列返回的日期数，`columns_used` 统计由评分列替代的详情页数。即使回读了详情，按内容 ID 唯一匹配的评分列仍可出现在 `deadline_evidence` 中，此时不计入替代页数。`column_notes` 保留回读原因和需复核的系统时间。接口失败会改用原生详情，必要详情也失败才会因此阻止写入。

`due.items` 与 `run.due_items` 使用相同的条目结构。

- `sources` 列出 `todo`、`announcement`、`content`、`grades`、`columns`、`detail` 中实际命中的来源。Content 项保留 `content_id`、`provider`（`content`、`blackboard`、`veriguide`）和父目录 `source_url`。
- `due_date` 是单个 ISO 日期或 `null`。只有交付区间时，`due_date` 为 `null`，`due_window` 含 ISO 日期 `start` 和 `end`。两端都没有写明年份时，区间还会带有 `year_inferred: true`。`content_due_text` 保留正文中的时间表述，便于核对具体时间、时区和相对期限。没有区间时 `due_window` 为 `null`。 同一份正文同时给出单日和区间或多个不同区间时，正文不会指定统一的 `due_date` 或 `due_window`。请结合 `content_due_text`、`deliverables` 和 `review_reasons` 核对每一步。其他来源仍可能提供主日期。
- `due_time` 为 24 小时制 HH:MM 或 HH:MM:SS，缺失或有冲突时为 `null`。只比较共同精度，不推算未提供的时刻。按 BB 显示的本地时间记录。
- 评分列使用 `columns` 标识，`deadline_evidence[].text` 保留接口时间原文，日期与时刻转换为北京时间。接口整分值按分钟与页面比对。非整分值回读详情，同分钟可补回秒数，双方明确给出不同秒数时保留冲突。回读原因见 `column_notes`。
- 同日不同的交付时刻会分别保存在 `deadline_evidence` 中，冲突时不自动选时刻。纸质版和电子版分别列出期限后，改期未指明适用副本时，保留原期限和新日期证据。若仅有正文给出多个互相冲突的日期，`needs_review` 为真，`due_date` 为空。公告或正文改期若只写明新日期，旧时刻仍可能出现在原文中，不能从原文直接回填 `due_time`。
- 原文缺年且无明确发布日期作参考时，证据可带 `year_inferred: true`。同月同日只有一个明确年份时会校准日期，保留推断标记以追溯原文。若选中日期的所有证据均来自推断，清单会标明年份待核实。
- `exam` 和 `quiz` 的 `due_date` 是举行日。同名的 My Grades 截止日期另行归入交付记录。若两种日期不一致，请按 `review_reasons` 分别核实。此类关联本身不计入同一任务的截止时间冲突。
- `deadline_evidence` 保留每条日期的 `source`、`date`、`time`、`text`、`url`。来源有冲突时 `date_conflict` 为真，`date_conflicts` 统计这类条目。同一正文或同一公告来源有多天的交付候选且无其他来源佐证时，`due_date` 为空。跨来源冲突时 `due_date` 仅供展示排序，按 To Do、原生详情、评分列、My Grades、Content、公告的次序回退。须核对各来源后再设置日历。
- `deliverables`、`requirements`、`evidence` 分别保存交付步骤、要求与原文摘录。遇到区间、日期冲突或不明确的要求时，请结合 `needs_review` 和 `review_reasons` 回到来源核对。两条命令的 `submission_status` 均为 `unknown`。
- Content 的勾选按课程 ID 与条目 ID 保留，各交付步骤还会比对步骤文本。没有内容 ID 的生成行按课程链接、日期、类型和标题精确匹配。单独列出的 `来源 · My Grades` 行只与独立评分记录匹配，不能把勾选转给同名作业。合并了评分信息的 To Do 仍按原任务匹配。标题比较保留符号和编号分隔，同一编号的 HW、Homework、Homework assignment、Assignment 等完整标题视为别名。完整项目阶段名中的罗马数字与对应阿拉伯数字可匹配，保留项目编号、阶段和交付物。旧行迁入 Content 时必须属于同一课程 ID，且名称、日期和候选归属都能核对。
- 旧的纯公告项目或未命名提交拆成更明确的条目时，先匹配已有名称。细分条目须在同课公告中保留原有摘录，才能替代消失的旧行。拆分前的勾选无法证明每项都已完成，需重新核对。
- 手写完成记录仅可匹配课程代码唯一、同日、同名的普通 To Do。缺少依据或候选不唯一时，新条目保持未勾选，可从 `needs_review` 与 `review_reasons` 查看原因。核对提示会保留到手动勾选或从清单移除该提示。请将清单保存在私人目录，避免公开课程内容。
- 同日的 To Do、测验和考试各自保留，不能仅凭编号或共同主题词认作同一件事。公告按场次匹配日期，再逐场应用 7 天回看限制。通用标题会附带明确的场次编号。同日不同编号分开勾选，完全重复的公告只计一次。
- 同一公告中，场次编号可写在日期之前或之后。多场并列且日期数与编号数一致时按顺序配对。成绩、报名、请假或复习的独立分句不提供举行日。补考单列。跨公告的改期和取消只覆盖发布日期更早、场次匹配的记录。
- 识别到变更时，课程的 `due_coverage` 记录包含 `event_changes` 数组，每项含 `kind`、`title`、`old_date`、`new_date`、`cancelled` 和原文摘录 `text`。日期未注明时为 `null`。若 `cancelled` 为假且 `new_date` 为空，需人工确认新安排。变更不计入待办总数。例如「原定 12 月 27 日的期末考试取消，改为 12 月 28 日举行」会记录一次改期，旧日期为 27 日，新日期为 28 日，`cancelled` 为假。其他活动的日期或尚未确定的候选日期不会作为这次改期的新日期。
- 同日同名的已勾选场次仍在列时，不能抵扣另一场未勾选的测验。仅当取消通知能唯一核对课程、类型、标题和原日期，且没有冲突时，才自动撤下对应旧行。其余缺失项仍会触发复查和写入保护。
- 公告是唯一来源时，交付要求仍可生成 `assignment`。缺少可靠名称的提交显示为「未命名提交」，保留 `deadline_evidence` 和 `review_reasons`，须先核实作业归属。

### fail 时 stdout 保持为空

出错时 stdout **不会**输出半个 JSON 文档（保持为空、便于脚本判断），
错误信息走 stderr 并以非零退出码结束。所以「先看退出码、再读 stdout」是最稳的写法：

```bash
if out=$(bb-sync --json course list 2>/dev/null); then
    echo "$out" | jq -r '.[].code'
else
    echo "列课失败（退出码 $?），请检查登录/网络" >&2
fi
```

## 退出码

退出码有明确语义，便于在 CI / 脚本里分支：

| 退出码 | 含义 |
| --- | --- |
| 0 | 成功 |
| 1 | 未分类错误 |
| 2 | 命令行用法错误 |
| 3 | 登录 / 凭据失败 |
| 4 | 配置文件问题 |
| 5 | 网络 / 代理 / 下载失败 |
| 6 | 目标不存在（课程、配置键等） |
| 7 | 环境依赖缺失（未检测到浏览器、浏览器启动失败等） |
| 8 | 用户中断 |

> 未捕获的意外异常统一归为 1，并会把堆栈打到 stderr。

### 在脚本里分支

```bash
bb-sync run
case $? in
    0) echo "同步完成" ;;
    3) echo "需要先 bb-sync auth login" >&2 ;;
    5) echo "网络/代理异常，检查 Clash 是否开启" >&2 ;;
    7) echo "缺浏览器，先跑 bb-sync doctor" >&2 ;;
    *) echo "其它错误" >&2 ;;
esac
```

## 退出码速查（实操）

| 场景 | 命令 | 退出码 |
| --- | --- | --- |
| 正常运行 | `bb-sync --version` | 0 |
| 无参数（显示帮助） | `bb-sync` | 0 |
| 未知命令 | `bb-sync nonsense` | 2 |
| 非法参数 | `bb-sync run --bogus` | 2 |
| 配置文件不存在 | `bb-sync --config /nope/a.yaml config get root` | 4 |
| 配置键不存在 | `bb-sync config get no_such_key` | 6 |
| 删除不存在的键 | `bb-sync config unset no_such_key` | 6 |

## CI 示例

一个「用 dry-run 做同步预检」的片段：

```yaml
- name: 预检（不实际下载）
  run: |
    bb-sync doctor --skip-network
    pending=$(bb-sync --json run --dry-run | jq '.would_download')
    echo "待下载 $pending 个文件"
```

> **提示**：`bb-sync run` 的诊断信息（含「同步计划」）全部走 stderr，
> 所以 `--json` 模式下 stdout 依然干净，可以放心重定向。
>
> 扫描完整时，非预览模式下的 `bb-sync run` 会生成或更新 `<root>/due.md`，汇总 To Do、公告和 Content 作业。
> 考完的测验和考试在「已过期事件」中保留 7 天。将 `- [ ]` 改成 `- [x]` 后，程序按 Content 标识或日期、课程、标题保留勾选。
> 生成区由 `<!-- bb-sync:begin -->` 和 `<!-- bb-sync:end -->` 包住，标记之外的手动待办、笔记和完成记录原样保留。
> 内容没有变化时不重写文件。`--dry-run` 只统计待办，不写文件。

## 相关

- 命令与参数总览：`bb-sync <命令> --help`
- 配置项说明：[config.md](config.md)
