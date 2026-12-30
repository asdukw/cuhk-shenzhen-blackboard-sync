# bb-sync 配置详解

第一次使用可以直接按[快速上手指南](../README.md#首次使用)运行。想改下载位置、同步范围或归档规则时，再调整 `config.yaml`。账号和密码通过 `bb-sync auth login` 录入，请勿写入这份文件。

## 配置文件在哪

在平时运行同步的目录里执行以下命令。示例适用于 Windows PowerShell 和 macOS 的 zsh / bash。

```shell
bb-sync config path
bb-sync config init
bb-sync config get root
```

`path` 显示目标文件路径。`init` 只在文件缺失时生成默认配置。`get root` 显示当前下载位置的设置值，可能仍包含 `~` 或相对路径。

程序按顺序选择**一份**配置文件，不合并多个文件。

1. 全局参数 `--config` 指定的文件，例如 `bb-sync --config "./term.yaml" config path`。
2. 当前工作目录下的 `config.yaml`。在源码仓库根目录运行时，[仓库配置](../config.yaml)将下载位置设为 `~/workspace`。
3. 用户配置 `~/.bb-sync/config.yaml`。首次创建的默认配置将下载位置设为 `~/courses`。

`~` 在 Windows 通常对应 `C:\Users\<用户名>`，在 macOS 通常对应 `/Users/<用户名>`。设置 `BB_SYNC_HOME` 可更改用户配置、浏览器数据和更新缓存所在的运行目录。当前工作目录的配置仍然优先。

没有指定 `--config` 且找不到配置时，首次 `run` 或 `due` 会自动创建用户配置。若用 `--config` 指定文件，请在同步前确认文件已存在。想按学期独立管理，可以这样做。

```shell
bb-sync --config "./term.yaml" config init
bb-sync --config "./term.yaml" config set root "./term-courses" --no-sync-home
bb-sync --config "./term.yaml" run --dry-run
```

最后一步会登录 Blackboard 预览，不下载附件、不写公告或待办，但可能创建下载根目录。确认目录和课程无误后，去掉 `--dry-run` 即可同步。

## 用命令行改配置（bb-sync config）

| 想做什么 | 命令 |
| --- | --- |
| 查看原始 YAML 和注释 | `bb-sync config show` |
| 校验配置，查看包含默认值和环境变量的结果 | `bb-sync --json config show` |
| 查看单项设置 | `bb-sync config get max_depth` |
| 调整本次同步位置 | `bb-sync run --root "~/University/courses"` |
| 保存下载位置，仅改当前配置 | `bb-sync config set root "~/University/courses" --no-sync-home` |
| 只同步两门课 | `bb-sync config set include "[CSC5010, DDA5002]"` |
| 移除课程筛选，恢复默认范围 | `bb-sync config unset include` |
| 恢复整组内置分类关键词 | `bb-sync config unset keywords` |
| 指定课程目录名 | `bb-sync config set course_dirs.CSC5010 CSC5010_AI` |
| 删除上述映射，恢复自动命名 | `bb-sync config unset course_dirs.CSC5010` |
| 手动编辑整份 YAML | `bb-sync config edit` |

**修改 `root` 要留意影响范围。** 对当前目录的配置或 `--config` 指定的文件执行 `config set root`、`config unset root` 时，默认也会更新用户配置里的 `root`。相对路径会先按目标配置所在目录转换成绝对路径，再同步到用户配置。加 `--no-sync-home` 可只改目标文件。其他字段不自动同步。

`set` 和 `unset` 只编辑目标项，支持单行和多行列表，以及 `course_dirs`、`keywords` 下的一级子键。命令行传入含空格或方括号的值时请加引号。修改映射中的单个值用点号，例如 `bb-sync config set keywords.tutorials "[tutorial, lab, quiz]"`。`set` 不接受整组 `keywords` 和 `course_dirs` 的替换，要一次修改整组请用 `bb-sync config edit`。

## 恢复默认值

以下示例先限定两门课，再取消筛选。它只修改配置，不会启动同步。

```shell
bb-sync config set include "[CSC5010, DDA5002]"
bb-sync config unset include
bb-sync config get include
```

没有环境变量覆盖时，最后一条命令输出 `all`。如果旧版本留下了无效的 `include: {}`，也可以直接执行后两条命令修复并核对。仍使用旧版命令行工具时，请改用 `bb-sync config set include all`。它会在文件里明确写入 `include: all`。

- `unset` 删除文件中的显式设置。`root`、`announcements`、`max_depth` 分别回到 `~/courses`、`true`、`3`。`course_dirs` 清空为 `{}`，恢复自动命名。
- `bb-sync config unset keywords` 恢复三类内置关键词。删除一个子键时会保留其余自定义类别，不会单独补回删除的类别。移除最后一个子键后恢复整组默认值。
- 环境变量仍优先于文件。要核对磁盘原文用 `bb-sync config show`，要核对包含环境变量和默认值的结果用 `bb-sync --json config show`。

程序会在保存前校验修改后的文件，校验时不叠加环境变量。联动修改 `root` 时，两份待写配置都要先通过校验。校验失败会保留原文件并返回退出码 4。若仍有其他错误，请按提示用 `bb-sync config edit` 修正。删除文件中不存在的键会返回退出码 6，即使 `config get` 可以读到它的默认值。

## 配置项一览

| 配置项 | 内置默认值 | 影响范围 |
| --- | --- | --- |
| `root` | `~/courses` | 课程目录和总清单 `due.md` 的存放位置 |
| `include` | `all` | `run` 和 `due` 扫描的课程 |
| `course_dirs` | `{}` | `course list` 和 `run` 的课程文件夹名 |
| `keywords` | 见下方示例 | `run` 下载附件的分类 |
| `announcements` | `true` | `run` 是否保存每门课的 `announcements.md` |
| `max_depth` | `3` | `run` 和 `due` 读取课程内容的目录层数 |

## root — 下载根目录

`run` 在根目录下为每门课建立文件夹。`run` 和 `due` 共用根目录里的 `due.md`。更换根目录不会搬迁原有文件、勾选或笔记。

| 写法 | 如何确定位置 |
| --- | --- |
| `root: ~/courses` | 用户主目录下的 `courses` |
| `root: ./courses` | 配置文件所在目录下的 `courses` |
| `bb-sync run --root "./courses"` | 本次命令运行目录下的 `courses` |
| `bb-sync due --root "~/University"` | 本次清单写入 `~/University/due.md` |

绝对路径可以写成 Windows 的 `D:/University/courses` 或 macOS 的 `/Volumes/Study/courses`。如果外接盘未连接，先挂载磁盘，或使用 `--root` 临时切换到可用目录。

## include — 同步范围

先运行 `bb-sync course list` 确认课程代码。可以用 `include: all` 同步全部，用 `include: CSC5010` 指定一门，或用 `include: [CSC5010, DDA5002]` 指定多门。请将示例代码替换为自己的课程。

```shell
bb-sync run --course CSC5010 --course DDA5002 --dry-run
bb-sync due --course CSC5010 --root "~/University/CSC5010"
```

`--course` 可重复，覆盖当次的 `include`。默认情况下，`course list` 和 `status` 都查询全部课程，需要时可分别使用 `--course` 筛选。

如果指定课程找不到，或本次范围未覆盖旧清单中的课程，程序会保护原来的 `due.md`。想长期保留单课清单，可以像第二行一样指定独立的根目录。脚本应检查[待办扫描状态](scripting.md#待办扫描状态)。

## course_dirs — 课程文件夹命名

```yaml
course_dirs:
  CSC5010: CSC5010_AI
  DDA5002: DDA5002_Optimization
```

键使用 `course list` 中的课程代码，值填写本地文件夹名。已有自己的归档目录时，可直接填写原目录名。未配置的课程按课程代码和标题关键词自动命名。

自动目录重名或已有其他课程标题的公告时，程序会尝试给目录名加上 Blackboard 课程 ID，例如 `TST1001_Writing_bb_12345_1`，以后单独同步时也会复用该目录。若自定义映射导致冲突，程序会在写入课程文件前停止。跨学期同名课程可移除对应映射，再用 `bb-sync course list` 核对分配结果。

## keywords — 内容归类

默认按下列关键词将附件归入三个子目录。

```yaml
keywords:
  assignments: ["assignment", "assessment", "group project", "homework", "作业", "hw"]
  tutorials: ["tutorial", "lab", "实验", "指导", "recitation"]
  lectures: ["lecture", "课件", "讲义", "slides", "notes", "note"]
```

1. 先看附件链接标题，标题未命中时再看内容区文件夹路径（含父目录）。
2. 对同一段文本依次匹配 `assignments`、`tutorials`、`lectures`。都未命中时归入 `lectures/`。
3. 作业附件的文件名中有可识别的编号时，再建子目录，例如 `HW2.pdf` 会放进 `assignments/hw2/`。

英文关键词忽略大小写，按词匹配，支持常见复数、紧跟数字和部分驼峰拼写。`lab` 能匹配 `Lab1`，不会命中 `Syllabus`。中文按包含关系匹配。

自定义 `keywords` 时，整组设置会替换内置关键词。建议保留三类列表，再增删需要的词。下方示例将 `quiz` 加入指导与实验类。

## announcements — 公告同步

默认开启。执行 `run` 时，有公告且归属和读取结果可确认的课程会保存 `announcements.md`。没有公告时不会创建空文件。

设为 `announcements: false` 只关闭公告文件的写入。`run` 和 `due` 仍会读取公告来核对作业、考试和改期，公告读取不完整时仍可能跳过待办写入。`due` 始终不写公告文件。

## max_depth — 递归深度

可设为 1 到 10 的整数。顶层课程内容区算第 1 层，默认扫描到第 3 层。设为 `1` 时不会进入子文件夹。

若提示还有目录未扫描，`run` 仍会处理已发现的附件，但 `run` 和 `due` 都会跳过此次清单写入。可先执行 `bb-sync config set max_depth 5`，再重新扫描。

## 完整示例

以下配置把两门课程分别归入 `AI` 和 `DL`，将两门课的待办汇总到 `~/University/courses/due.md`。请按自己的课程和目录调整。

```yaml
root: ~/University/courses
include: [CSC5010, MDS5122]
course_dirs:
  CSC5010: AI
  MDS5122: DL
keywords:
  assignments: ["assignment", "assessment", "group project", "homework", "作业", "hw"]
  tutorials: ["tutorial", "lab", "实验", "指导", "recitation", "quiz"]
  lectures: ["lecture", "课件", "讲义", "slides", "notes", "note"]
announcements: true
max_depth: 5
```

## 配置优先级

选定配置文件后，同一项设置依次以**命令行参数 → 环境变量 → 配置文件 → 内置默认值**为准。例如 `--root` 会覆盖 `BB_SYNC_ROOT` 和配置中的 `root`。

环境变量适合临时切换下载位置或扫描深度。在 Windows PowerShell 中执行以下命令。

```powershell
$env:BB_SYNC_ROOT = "$HOME/University/courses"
$env:BB_SYNC_MAX_DEPTH = "5"
bb-sync --json config show
```

在 macOS 的 zsh / bash 中执行以下命令。

```bash
export BB_SYNC_ROOT="$HOME/University/courses"
export BB_SYNC_MAX_DEPTH=5
bb-sync --json config show
```

以上变量对当前终端及其子进程生效。`BB_SYNC_ROOT` 使用相对路径时，也以配置文件所在目录为起点。还可用 `BB_SYNC_ANNOUNCEMENTS=false` 关闭公告归档，用 `BB_SYNC_INCLUDE=CSC5010` 选择一门课。环境变量按字符串读取，多个课程代码请用 YAML 列表或重复的 `--course`。`course_dirs` 和 `keywords` 这样的映射请在配置文件中设置。

如需关闭版本更新检查，设置环境变量 `BB_SYNC_NO_UPDATE_CHECK=1`。此开关独立于 YAML 配置。

## 常见问题

- **换个终端目录后配置变了？** 在两个目录分别运行 `bb-sync config path`。如需固定配置文件，使用绝对路径的 `--config`。
- **文件里的值和同步结果不一致？** 对照 `bb-sync config show` 和 `bb-sync --json config show`，检查环境变量、命令行覆盖及相对路径的起点。
- **以前执行过 `unset include`，现在校验失败？** 先用 `bb-sync config path` 确认目标文件。升级到含修复的版本后，按[恢复默认值](#恢复默认值)处理。
