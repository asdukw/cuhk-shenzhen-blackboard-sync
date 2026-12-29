# bb-sync 配置参考

`bb-sync` 的同步目录、课程筛选、内容归类与递归深度由 `config.yaml` 控制，配置解析与校验位于 `src/bb_sync/core/config.py`，行级编辑位于 `src/bb_sync/core/config_store.py`，命令入口位于 `src/bb_sync/commands/config.py`。

## 配置文件位置与运行时目录

源码位置：`src/bb_sync/paths.py`、`src/bb_sync/core/config.py`。

`bb-sync` 按以下顺序定位配置文件，命中即停止：

1. 全局参数 `--config <路径>` 显式指定的文件。
2. 当前工作目录下的 `./config.yaml`（用于项目内局部覆盖）。
3. 用户运行时目录下的 `$BB_SYNC_HOME/config.yaml`（默认 `~/.bb-sync/config.yaml`）。

默认用户配置文件路径：

- Windows：`C:\Users\<用户名>\.bb-sync\config.yaml`
- macOS：`/Users/<用户名>/.bb-sync/config.yaml`

执行 `bb-sync run`、`bb-sync due`、`bb-sync config init`、`bb-sync config set` 或 `bb-sync config edit` 时，若未通过 `--config` 指定路径且配置文件不存在，工具会自动在默认位置生成带注释的默认配置。使用 `--config` 指向不存在的文件时，命令直接返回 `ConfigError`（退出码 4）。

整个运行时目录默认位于 `~/.bb-sync/`，可通过环境变量 `BB_SYNC_HOME` 重定向。该目录包含以下子项：

| 路径 | 用途 |
| --- | --- |
| `config.yaml` | 用户级配置文件 |
| `.browser-profile/<chrome\|edge>/` | 隔离的浏览器用户数据与登录态 |
| `.browser-profile/leases/` | 多进程浏览器租约锁与会话元数据 |
| `downloads/<sha256>.json` | 按课程目录与附件 URL 隔离的下载版本核验记录 |
| `downloads/<sha256>.lock` | 按课程目录区分的写入锁，进程结束后自动释放，锁文件可以保留 |
| `course_activity.json` | 各课程最近活跃日期与变更摘要（用于长期未更新退役提醒） |
| `update-check.json` | 新版本检查结果缓存（24 小时 TTL，临时文件 + `os.replace` 原子写入） |
| `browser.log` | 后台浏览器进程的标准输出与错误日志 |

## 配置优先级与环境变量

单个配置项按以下优先级确定，序号小的覆盖序号大的：

1. 命令行参数（例如 `bb-sync run --root ~/University/courses`）。
2. 环境变量 `BB_SYNC_<KEY>`（例如 `BB_SYNC_ROOT=~/University/courses`）。
3. 生效的 `config.yaml` 文件。
4. `Settings` 内置默认值（例如 `root: ~/courses`）。

配置项对应的环境变量名为 `BB_SYNC_` 加上配置项名称的大写形式。除配置项变量外，`bb-sync` 还支持以下运行时环境变量：

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `BB_SYNC_HOME` | `~/.bb-sync` | 重定向运行时目录（配置、浏览器 profile、下载版本记录、更新缓存） |
| `BB_SYNC_<KEY>` | 无 | 覆盖 `config.yaml` 中对应键（支持下表全部配置项） |
| `BB_SYNC_NO_UPDATE_CHECK` | 未设置 | 设为任意非空值时关闭命令成功后的自动更新检查 |
| `BB_SYNC_NO_UPDATE_NOTIFIER` | 未设置 | `BB_SYNC_NO_UPDATE_CHECK` 的兼容别名，任意非空值关闭自动更新检查 |
| `NO_UPDATE_NOTIFIER` | 未设置 | 通用禁用开关，任意非空值关闭自动更新检查 |
| `CI` / `GITHUB_ACTIONS` / `GITLAB_CI` / `CIRCLECI` / `BUILDKITE` / `JENKINS_URL` 等 | 未设置 | 任一常见 CI 环境变量为真值时自动跳过更新检查 |
| `CHROME_EXECUTABLE_PATH` | 未设置 | 显式指定本机 Chrome 或 Edge 可执行文件路径，跳过自动探测 |
| `NO_COLOR` | 未设置 | 设为任意非空值时关闭终端 ANSI 着色 |
| `EDITOR` | macOS 默认 `open -t`，其他 Unix 默认 `vi` | 指定 `bb-sync config edit` 使用的编辑器（Windows 使用系统文件关联） |

自动更新检查采用 `gh` 风格的非阻塞设计：结果（含失败）缓存在 `update-check.json`，24 小时内不重复访问网络；缓存缺失或过期时只在命令分发阶段由后台 daemon 线程以短超时异步刷新，主命令退出不等待网络。提示仅在命令成功结束且 `stderr` 为交互式 TTY 时输出到 `stderr`（两行：`当前版本 → 最新版本` 与按安装方式生成的一行升级命令 / Release 链接），stdout 始终保持干净。`--json`、`--quiet`、`--help`、`--version`、shell 补全、CI 环境，以及上述任一禁用环境变量生效时均完全静默且不发起检查；命令以非零退出码或中断结束时不会追加升级提示。

在终端中临时覆盖配置项的写法：

Windows PowerShell：

```powershell
$env:BB_SYNC_ROOT = "~/University/courses"
$env:BB_SYNC_MAX_DEPTH = "2"
$env:BB_SYNC_NO_UPDATE_CHECK = "1"
bb-sync run
```

macOS zsh / bash：

```bash
export BB_SYNC_ROOT="$HOME/University/courses"
export BB_SYNC_MAX_DEPTH=2
export BB_SYNC_NO_UPDATE_CHECK=1
bb-sync run
```

## 使用 bb-sync config 读写配置

`bb-sync config` 通过行级编辑读写当前生效的配置文件，保留原有注释与未知键。需要操作指定文件时，在子命令前加全局选项 `--config <路径>`。

Windows PowerShell：

```powershell
bb-sync config path
bb-sync config init
bb-sync config show
bb-sync config get root
bb-sync config set root "~/University/courses"
bb-sync config set root "~/University/courses" --no-sync-home
bb-sync config set include "[CSC5010, DDA5002]"
bb-sync config set course_dirs.CSC5010 CSC5010_AI
bb-sync config unset root
bb-sync config unset root --no-sync-home
bb-sync config edit
```

macOS zsh / bash：

```bash
bb-sync config path
bb-sync config init
bb-sync config show
bb-sync config get root
bb-sync config set root ~/University/courses
bb-sync config set root ~/University/courses --no-sync-home
bb-sync config set include "[CSC5010, DDA5002]"
bb-sync config set course_dirs.CSC5010 CSC5010_AI
bb-sync config unset root
bb-sync config unset root --no-sync-home
bb-sync config edit
```

修改或删除 `root` 时，若当前生效的配置文件不是 `~/.bb-sync/config.yaml`（例如命中了当前目录的 `./config.yaml`），`config set` 与 `config unset` 默认同步更新 `~/.bb-sync/config.yaml`，避免切换到其他目录后读取旧的下载路径。若传入的 `root` 为相对路径，同步写入用户级配置前会按当前配置文件所在目录解析为绝对路径。仅需修改当前生效文件时，追加 `--no-sync-home`。

在子命令前加 `--json` 可输出机器可读 JSON（例如 `bb-sync --json config get root`），完整结构见 [scripting.md](scripting.md)。

## 配置项参考

| 配置项 | 类型与默认值 | 环境变量 | CLI 覆盖 | 用途 |
| --- | --- | --- | --- | --- |
| `root` | `str`，默认 `"~/courses"` | `BB_SYNC_ROOT` | `run --root` / `due --root` | 课程资料与 `due.md` 的根目录 |
| `include` | `"all" \| list[str]`，默认 `"all"` | `BB_SYNC_INCLUDE` | `run --course` / `due --course` / `course list --course` | 筛选要处理的课程代码 |
| `retired` | `list[str]`，默认 `[]` | `BB_SYNC_RETIRED` | `run` / `due` / `status` / `grades` 的 `--include-retired` | 已退役课程列表，默认跳过（不删本地文件） |
| `stale_days` | `int`（`>= 0`），默认 `30` | `BB_SYNC_STALE_DAYS` | 无 | 连续无更新提醒退役的天数阈值（`0` 关闭） |
| `course_dirs` | `dict[str, str]`，默认 `{}` | `BB_SYNC_COURSE_DIRS` | 无 | 课程代码到本地文件夹名的显式映射 |
| `keywords` | `dict[str, list[str]]`，见下文 | `BB_SYNC_KEYWORDS` | 无 | 内容区文件归类关键词 |
| `announcements` | `bool`，默认 `true` | `BB_SYNC_ANNOUNCEMENTS` | 无 | 是否由 `run` 写入 `announcements.md` |
| `max_depth` | `int`（1-10），默认 `3` | `BB_SYNC_MAX_DEPTH` | 无 | 内容区子文件夹最大递归层数 |
| `weights` | `dict[str, dict[str, float]]`，默认 `{}` | `BB_SYNC_WEIGHTS` | 无 | `grades` 使用的课程考核权重 |

顶层存在未列出的键时，`Settings` 会忽略它们而不报错（`extra = "ignore"`）。

### root

```yaml
root: ~/courses
```

`root` 支持 `~` 展开与相对路径。相对路径以配置文件所在目录为基准解析，而不是以运行命令时的当前工作目录为基准。每门课在 `root` 下建立一个独立目录，全部课程的待办汇总写入 `<root>/due.md`。

### include

```yaml
include: all
# 如只选两门课，将上一行替换为以下配置
# include: [CSC5010, DDA5002]
```

设为 `all` 时选择账号下的全部课程，再按 `retired` 过滤。单个代码（如 `include: CSC5010`）会转换为列表。传入一个或多个 `--course` 时覆盖本项。通过环境变量指定多门课时，使用 YAML 列表，如 `[CSC5010, DDA5002]`。

`run` 和 `due` 只能用覆盖原清单范围的完整扫描结果更新 `due.md`。若指定了 Blackboard 中找不到的课程，部分扫描不会写回清单。完全没有找到课程时命令会报错。

### retired

```yaml
retired: [CSC1001, MAT1001]
```

已退役的课程标识列表（支持课程代码、完整课程标题、本地目录名或内部 ID，大小写不敏感），独立于 `include` 管理。列在此处的课程默认在 `bb-sync run`、`bb-sync due`、`bb-sync status` 和 `bb-sync grades` 中跳过，不会删除已下载的本地文件；需要单次临时包含时在命令上加 `--include-retired`。可用 `bb-sync course retire <课程...>` 与 `bb-sync course unretire <课程...>` 幂等增删，也支持环境变量 `BB_SYNC_RETIRED`（如 `BB_SYNC_RETIRED="[CSC1001, MAT1001]"` 或单值 `CSC1001`）。

退役建议会显示完整课程标题，并优先使用 Blackboard 课程 ID。只想退役一个学期时，请使用 `course list` 中的 ID。按课程代码退役会影响所有同码学期。退役标识同时匹配一门课的课号或完整标题与另一门课的目录名时，程序提示歧义并优先匹配课号或完整标题。即使只用 `--course` 选择一门，目录名归属也按全部课程判断。

如果退役使本轮范围比原清单更小，`run` 和 `due` 会保留原清单。可用 `bb-sync due --include-retired` 临时包含退役课程，或用 `bb-sync due --root ./current-term` 单独保存本学期清单。详见[待办保护](commands.md#何时保留原清单)。

### stale_days

```yaml
stale_days: 30
```

课程连续多少天未观察到任何更新（新下载/更新附件、公告变化、待办/作业变化或近期公告发布日期）且当前没有任何尚未到期的未来 deadline 时，在 `bb-sync run` 末尾向 stderr 输出低打扰的退役建议。合法范围为非负整数（`>= 0`）：设为 `0` 时关闭退役提醒；设为负数报 `ConfigError`（退出码 4）。支持环境变量 `BB_SYNC_STALE_DAYS`。

程序检查已识别的交付日期和区间结束日。识别到未决交付、扫描不完整或附件下载失败时，暂缓建议退役该课。完整扫描发现作业要求或交付方式变化时会刷新活跃日期。升级后首次补录要求摘要仅建立基线。

**退役前请人工确认。** 电子版已到期，纸质版写着“明天提交”或另起一句“具体日期待定”时，程序仍可能给出退役建议。请逐项核对交付要求和课程 ID。不要根据 `stale_courses` 自动执行退役。

### course_dirs

```yaml
course_dirs:
  CSC5010: CSC5010_AI
  DDA5002: DDA5002_Optimization
```

键为课程代码，值为 `<root>` 下的本地文件夹名。未在映射中列出的课程按 `课程代码_标题关键词` 自动生成目录名（例如 `MDS5122_Deep_Learning`）。需要保持既有目录名称不变时，将对应课程代码显式写入此映射。

实际执行 `run` 时，课程目录内的 `.bb-sync-course.json` 记录 Blackboard 课程 ID。`grades --write` 只写 `grades.md`，把 ID 放在标题下的隐藏注释里。自动命名时，课程改名后仍沿用同一 ID 的唯一旧目录。同名新课使用带 ID 的目录，如 `TST1001_Writing_bb_12345_1`。可用 `course list` 查看分配结果。

已有文件却无法确认归属的旧目录会原样保留，自动命名可能导致重新下载资料。指定的 `course_dirs` 发生冲突时，工具跳过受影响的写入，保留原待办清单。所有目标都冲突时会报配置错误。可先备份并核对旧资料，移除同码课程的固定映射后再同步。

每门课请使用独立目录。两课共用尚无归属的目录时，`run` 和 `grades --write` 拒绝写入。已有归属的目录只允许对应课程写入。两门课的目录存在父子关系时，两者都不能写入。单课筛选不会解除这些限制。

macOS 下，即使固定目录只有 Finder 生成的 `.DS_Store`，也可能触发归属冲突。此时为该课指定一个尚未创建的独立目录，再核对同步结果。保留原目录及其内容。

### keywords

```yaml
keywords:
  assignments: ["assignment", "assessment", "group project", "homework", "作业", "hw"]
  tutorials: ["tutorial", "lab", "实验", "指导", "recitation"]
  lectures: ["lecture", "课件", "讲义", "slides", "notes", "note"]
```

下载文件按以下规则归入三个子目录：

| 子目录 | 归类规则 |
| --- | --- |
| `assignments/` | 命中 `assignments` 关键词；文件名含作业编号（如 `HW1`、`Assignment 2`、`作业3`）时归入 `assignments/hwN/` |
| `tutorials/` | 命中 `tutorials` 关键词 |
| `lectures/` | 命中 `lectures` 关键词，或未命中任何关键词时的兜底目录 |

匹配大小写不敏感。英文关键词按整词边界匹配（允许复数后缀 `-s` / `-es` 及紧跟数字，如 `lectures`、`hw1`），避免 `lab` 命中 `Syllabus` 等单词内部子串；中文关键词按包含匹配。匹配优先级为 `assignments` > `tutorials` > `lectures`；优先匹配文件标题，未命中时再匹配内容区完整文件夹路径（含父级子文件夹名）。

### announcements

```yaml
announcements: true
```

此项只控制 `run` 是否保存 `announcements.md`。即使设为 `false`，`run` 和 `due` 仍会读取公告以核对待办。公告归属不明或复查未通过时，保留受影响课程的旧公告，附件仍可同步。

### max_depth

```yaml
max_depth: 3
```

限制抓取课程内容区时下钻子文件夹的最大层数，合法范围为 1-10。设为 `1` 表示仅抓取内容区第一层的文件，不进入子文件夹。若仍有目录未读，待办扫描被标为不完整。可根据 `due_coverage[].content_errors` 提示提高深度后重试。

### weights

```yaml
weights:
  CSC5010:
    Homework: 30
    Midterm: "25%"
    Final: 45
```

按课程代码填写类别或关键词及百分比。每项取值 0 到 100，支持数字或百分数字符串。请使用课程实际公布的方案，示例数值仅演示格式。`bb-sync grades` 会标明估算来源，列出未能匹配类别的条目，并保留页面的官方总评。未配置的课程只展示页面数据。详情见[成绩字段](scripting.md#grades-的权重旧学期行与-total-核对字段)。

## 完整配置示例

```yaml
root: ~/University/courses

include: [CSC5010, MDS5122]

retired: [CSC1001]

stale_days: 30

course_dirs:
  CSC5010: AI
  MDS5122: DL

keywords:
  assignments: ["assignment", "assessment", "group project", "homework", "作业", "hw"]
  tutorials: ["tutorial", "lab", "实验", "指导", "recitation"]
  lectures: ["lecture", "课件", "讲义", "slides", "notes", "note"]

announcements: true

max_depth: 2

weights:
  CSC5010:
    Homework: 30
    Midterm: 25
    Final: 45
```

## 常见配置问题

### 修改 config.yaml 后未生效

运行 `bb-sync config path` 确认实际生效的配置文件路径。若当前工作目录存在 `./config.yaml`，它会优先于 `~/.bb-sync/config.yaml` 生效；同时检查终端中是否设置了 `BB_SYNC_<KEY>` 环境变量。

### 命令行 --root 与配置 root 同时指定

命令行 `--root` 仅在当次运行生效，优先级高于环境变量与 `config.yaml`。需要永久更改默认下载目录时，使用 `bb-sync config set root <目录>`。

### 恢复默认配置

先运行 `bb-sync config path` 确认生效文件路径，删除该文件后重新运行 `bb-sync config init` 即可生成全新默认配置。若仅需恢复单个键，运行 `bb-sync config unset <键>`。
