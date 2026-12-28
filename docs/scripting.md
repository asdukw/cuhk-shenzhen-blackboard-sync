# 在脚本与 CI 中使用 bb-sync

本文定义 `bb-sync` 的输出通道、`--json` 数据契约与进程退出码。行为锚定于 `src/bb_sync/cli.py`、`src/bb_sync/core/output.py`、`src/bb_sync/core/errors.py` 与 `src/bb_sync/commands/*.py`。

## 输出通道与着色规则

`bb-sync` 严格分离数据输出与诊断输出，命令可直接接入管道：

| 通道 | 内容 | 典型用法 |
| --- | --- | --- |
| stdout | 结构化结果（人读表格 / 文本，或 `--json` 下的单个 JSON 文档） | 接入 `jq`、`ConvertFrom-Json` 或重定向到文件 |
| stderr | 日志、进度、同步计划、警告、错误提示与新版本通知 | 人工查看，或在脚本中单独记录 / 丢弃 |

着色仅在交互式终端生效。stdout 被重定向、终端不支持颜色、环境变量 `NO_COLOR` 非空或启用 `--json` 时，ANSI 转义序列自动关闭。

更新检查采用 `gh` 风格的非阻塞提醒：结果（含失败）缓存在 `~/.bb-sync/update-check.json`（24 小时 TTL），缓存未过期时零网络请求；缓存缺失或过期时只在命令启动/分发阶段由后台 daemon 线程以短超时（约 2 秒）异步刷新，主命令结束时最多等待约 50ms 读取已完成结果或上次缓存，绝不因慢网络或断网拖慢退出。

只有同时满足「stderr 是交互式 TTY」「命令以退出码 0 正常结束」「未启用 `--json` / `--quiet`」「非帮助 / 版本 / shell 补全等元命令」「不在 CI 环境」「未设置禁用环境变量」时，才会在命令结束后向 stderr 输出 1–2 行升级提示：第一行显示 `当前版本 → 最新版本`，第二行给出根据安装方式（`uv tool` / `pip` / `pipx` / 可编辑源码）生成的可直接复制的一行升级命令与 Release 链接。提示永远不写 stdout，网络 / DNS / SSL / 解析 / IO 异常全部静默吞掉，不影响主命令退出码；命令失败或被中断时不会在报错信息后追加提示。

禁用更新检查的环境变量为现有 `BB_SYNC_NO_UPDATE_CHECK`，并兼容 `BB_SYNC_NO_UPDATE_NOTIFIER` 与通用 `NO_UPDATE_NOTIFIER`（任一设为非空值即关闭）；`CI`、`GITHUB_ACTIONS`、`GITLAB_CI`、`CIRCLECI`、`BUILDKITE`、`JENKINS_URL` 等常见 CI 环境变量为真值时自动静默。

## 全局 --json 契约

`--json` 是全局选项，必须写在子命令之前：

```text
bb-sync --json <子命令> [参数...]
```

启用 `--json` 后，命令成功时 stdout 有且仅有一个合法 JSON 文档（`config path` 除外，它始终输出单行纯文本路径）。

大多数命令失败时 stdout 保持为空，错误详情写向 stderr 并返回非零退出码；两类带逐项报告的命令例外：

- `doctor`：必查项缺失时先向 stdout 输出完整体检 JSON，再以退出码 7 结束。
- `cte`：部分课程评教失败时先向 stdout 输出逐门结果 JSON，再以退出码 1 结束。

脚本应先检查退出码，再按命令约定决定是否解析 stdout。

Windows PowerShell：

```powershell
$out = bb-sync --json course list 2>$null
if ($LASTEXITCODE -eq 0) {
    $out | ConvertFrom-Json | ForEach-Object { $_.code }
} else {
    Write-Error "列课失败（退出码 $LASTEXITCODE），请检查登录态或网络"
}
```

macOS zsh / bash：

```bash
if out=$(bb-sync --json course list 2>/dev/null); then
    echo "$out" | jq -r '.[].code'
else
    echo "列课失败（退出码 $?），请检查登录态或网络" >&2
fi
```

## 命令 JSON 输出参考

下表覆盖全部 12 个子命令组在 `--json` 下的 stdout 输出格式：

| 命令 | stdout JSON 结构 | 说明 |
| --- | --- | --- |
| `course list` | `[{"id","code","title","folder","retired"}, ...]` | 数组，每项对应一门课程；`retired` 为布尔值，标记是否命中配置里的 `retired` 列表 |
| `course retire` | `{"action":"retire","path","added","already_retired","retired"}` | 幂等加入 `retired` 列表；`added` 为本次新增项，`already_retired` 为已在列表中的项，`retired` 为更新后的完整列表 |
| `course unretire` | `{"action":"unretire","path","removed","not_found","retired"}` | 幂等移出 `retired` 列表；`removed` 为本次移除项，`not_found` 为原本不在列表中的项，`retired` 为更新后的完整列表 |
| `run` | `{"downloaded","exists","would_download","empty","failed","courses","files","stale_courses"}` | `files` 仅含本轮新落盘文件（`--dry-run` 时为空数组），元素为 `{"course","category","name","path"}`，`name` 为相对课程目录路径，`path` 为绝对路径；`stale_courses` 为达到退役提醒条件的课程数组，元素为 `{"course","course_id","title","inactive_days","last_activity_at"}` |
| `due` | `{"path","total","failed","announcement_failed","courses","items"}` | `items` 元素含 `course_id`、`course_code`、`course_title`、`title`、`due_date`（ISO 日期或 `null`）、`due_text`、`kind`（`task` / `quiz` / `exam` / `assignment`）、`aliases` |
| `submit`（预览，无 `--yes`） | `{"course_id","content_id","url","files","resubmit","submitted"}` | `submitted` 恒为 `false`，不含 `page_url` 与 `message` |
| `submit --yes` | `{"course_id","content_id","url","files","resubmit","submitted","page_url","message"}` | 站点回执确认后 `submitted` 为 `true`；`resubmit` 表示是否启用 Start New 追加提交 |
| `status` | `{"courses","failed","total","items"}` | `items` 元素含 `course_id`、`course_code`、`course_title`、`title`、`status`（`submitted` / `graded` / `grading` / `upcoming` / `unknown`）、`due_text`、`last_activity`、`grade`、`points_possible`、`content_id`、`submitted_at`、`files`；默认省略 `upcoming`，加 `--all` 才包含 |
| `sis course` | `{"term":{"code","label"},"career":{"code","label"},"courses"}` | 每门课含 `code`、`title`、`units`、`grading_basis`、`description`、`textbook`、`sections`；每个教学班含 `section`、`component`、`class_number`、`status`、`campus`、`instruction_mode`、`capacity`、`enrolled`、`available_seats`、`waitlist_capacity`、`waitlist_total`、`consent`、`meetings`（`days_times` / `room` / `instructor` / `dates`） |
| `sis cart` | `{"term","count","items"}` | `items` 元素含 `course_code`、`title`、`section`、`component`、`class_number`、`days_times`、`room`、`instructor`、`units`、`status` |
| `sis add` / `sis remove` | `{"action","term","message","hint","count","items"}` | `action` 为 `add` 或 `remove`，`items` 结构同 `sis cart`；SIS 拒绝时命令以退出码 1 结束、stdout 为空，错误与中文建议走 stderr |
| `cte` | `{"pending","submitted","failed","dry_run"?,"items"}` | 无待评教课程时省略 `dry_run`；`items` 元素为 `{"course","status","error"?}`，`status` 为 `preview` / `submitted` / `failed`；存在失败项时先输出 JSON 再以退出码 1 结束 |
| `skill install` / `skill update` | `{"action","name","path","installed","managed","state","installed_version","installed_hash","bundled_version","bundled_hash","files"}` | `action` 为 `installed` 或 `updated` |
| `skill status` | `{"name","path","installed","managed","state","installed_version","installed_hash","bundled_version","bundled_hash","files"}` | `state` 为 `missing` / `unmanaged` / `modified` / `outdated` / `up_to_date` |
| `doctor` | `{"ok","checks":[{"label","ok","detail","hint","required"}]}` | 必查项缺失时输出该 JSON 后以退出码 7 结束 |
| `doctor --list` | `{"checks":["python","git","browser","network","credentials","browser_backend"]}` | 仅列出体检项名称，不执行检查 |
| `auth login` | `{"saved":true,"backend":"keyring"}` | 交互式录入凭据成功后输出 |
| `auth logout` | `{"removed":bool}` | `removed` 表示钥匙串中是否实际删除了凭据 |
| `auth status` | `{"configured":bool,"source","account"}` | `account` 已脱敏；未配置时 `source` 与 `account` 为 `null` |
| `browser status` | `{"running":bool,"browser","executable","mode","port","profile"}` | 未运行时除 `running` 外其余字段为 `null` |
| `browser stop` | `{"stopped":bool}` | `stopped` 表示本次是否关闭了正在运行的实例 |
| `config show` | 解析后的完整配置对象 | 等价于 `Settings` 序列化结果 |
| `config get <key>` | 对应键的值 | 标量、列表或对象，取决于目标键 |
| `config set` / `config unset` | `{"path","action","key","value"?,"synced_path"?}` | `unset` 无 `value`；同步更新用户级 `root` 时包含 `synced_path` |
| `config init` | `{"path","created":bool}` | `created` 表示是否新建了文件 |
| `config edit` | `{"path","opened":true}` | 调起编辑器后输出 |
| `config path` | 纯文本路径 | 始终输出单行文件路径，不包 JSON |

## 退出码参考

`ExitCode` 枚举定义在 `src/bb_sync/core/errors.py`，所有可预期错误都映射到下列整数；未捕获的意外异常归入退出码 1，并向 stderr 输出堆栈：

| 退出码 | 异常类 | 含义 |
| --- | --- | --- |
| 0 | 无 | 执行成功 |
| 1 | `BbSyncError` | 未分类错误或未捕获异常 |
| 2 | `UsageError` | 命令行用法或参数错误 |
| 3 | `AuthError` | 登录失败、凭据缺失或失效 |
| 4 | `ConfigError` | 配置文件缺失、YAML 语法错误或字段校验失败 |
| 5 | `NetworkError` | 网络不可达、代理异常或下载校验失败 |
| 6 | `NotFoundError` | 课程、配置键或目标文件不存在 |
| 7 | `EnvironmentError_` | 环境依赖缺失、浏览器启动失败、并发模式冲突或运行中途断线 |
| 8 | `KeyboardInterrupt` / `Abort` | 用户中断 |

按退出码做分支处理的示例：

Windows PowerShell：

```powershell
bb-sync run
switch ($LASTEXITCODE) {
    0 { Write-Output "同步完成" }
    3 { Write-Error "需要先运行 bb-sync auth login" }
    5 { Write-Error "网络或下载异常，检查网络或代理后重试" }
    7 { Write-Error "运行环境未就绪，先运行 bb-sync doctor" }
    default { Write-Error "执行失败（退出码 $LASTEXITCODE）" }
}
```

macOS zsh / bash：

```bash
bb-sync run
case $? in
    0) echo "同步完成" ;;
    3) echo "需要先运行 bb-sync auth login" >&2 ;;
    5) echo "网络或下载异常，检查网络或代理后重试" >&2 ;;
    7) echo "运行环境未就绪，先运行 bb-sync doctor" >&2 ;;
    *) echo "执行失败（退出码 $?）" >&2 ;;
esac
```

常见边界命令的退出码对照：

| 场景 | 命令 | 退出码 |
| --- | --- | --- |
| 查看版本 | `bb-sync --version` | 0 |
| 无参数运行（打印帮助） | `bb-sync` | 0 |
| 未知子命令 | `bb-sync nonsense` | 2 |
| 非法选项 | `bb-sync run --bogus` | 2 |
| 显式配置文件不存在 | `bb-sync --config /nope/a.yaml config get root` | 4 |
| 读取不存在的配置键 | `bb-sync config get no_such_key` | 6 |
| 删除不存在的配置键 | `bb-sync config unset no_such_key` | 6 |

## CI 预检示例

CI 环境会自动跳过更新检查；以下 GitHub Actions 步骤显式设置禁用变量，演示在完全关闭自动更新检查的前提下执行离线环境体检与同步预检（不实际落盘）：

```yaml
- name: 预检（不实际下载）
  env:
    BB_SYNC_NO_UPDATE_CHECK: "1"
  run: |
    bb-sync doctor --skip-network
    pending=$(bb-sync --json run --dry-run | jq '.would_download')
    echo "待下载 $pending 个文件"
```

## 相关文档

- 配置项与环境变量参考：[config.md](config.md)
- 架构与模块约束：[architecture.md](architecture.md)
- 各子命令完整参数：`bb-sync <子命令> --help`
