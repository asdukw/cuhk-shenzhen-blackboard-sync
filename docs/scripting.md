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
| `run` | 对象：`{"downloaded","exists","would_download","empty","failed","courses","files"}`；`files` 是本次**真正新落盘**的文件（dry-run 时为空），元素为 `{"course","category","name","path"}`——`name` 相对课程目录、`path` 为绝对路径 |
| `due` | 对象：`{"path","total","failed","announcement_failed","courses","items"}`；`items` 含课程、标题、类型（`task` / `quiz` / `exam`）、ISO 日期与 `aliases`（来源分歧时公告里的另一种叫法，否则为空数组） |
| `submit` | 对象：`{"course_id","content_id","url","files","resubmit","submitted","page_url","message"}`；`resubmit` 表示是否启用 Start New 追加提交流程；预览（未加 `--yes`）时 `submitted` 为 `false`，真正提交成功后才为 `true` |
| `status` | 对象：`{"courses","failed","total","items"}`；`items` 含 `course_id`、`course_code`、`title`、`status`（`submitted` / `graded` / `grading` / `upcoming` / `unknown`）、`due_text`、`last_activity`、`grade`、`points_possible`、`content_id`、`submitted_at`、`files`。默认省略 `upcoming`，加 `--all` 才包含 |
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
> 正常模式下 `bb-sync run` 还会生成或更新 `<root>/due.md`（含公告里带日期的课堂测验、
> 考试与作业 deadline；考完的测验 / 考试归入最后的「已过期事件」，保留 7 天后不再收录；
> 每条待办是可勾选的任务列表 `- [ ]`，手动改成 `- [x]` 后下次同步会按「日期 + 课程 +
> 标题」认回同一条并保留勾选；手写的完成记录也会按「课程 + 编号 / 主题词」认回同一条；
> 生成区由 `<!-- bb-sync:begin -->` / `<!-- bb-sync:end -->` 包住，标记之外的手动待办、
> 笔记和完成记录原样保留；内容没有变化时不重写文件，避免只产生一行「更新时间」的
> diff）；`--dry-run` 只统计待办，不会写文件。

## 相关

- 命令与参数总览：`bb-sync <命令> --help`
- 配置项说明：[config.md](config.md)
