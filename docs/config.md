# bb-sync 配置详解

`bb-sync` 的所有行为都由一份 `config.yaml` 控制。本文档介绍每个配置项的作用、默认值和常见改法。

## 配置文件在哪

- **默认位置**：`~/.bb-sync/config.yaml`（Windows 即
  `C:\Users\<你>\.bb-sync\config.yaml`，macOS 即 `/Users/<你>/.bb-sync/config.yaml`）
- **自动生成**：首次执行同步（`bb-sync run`）或修改配置时，如果找不到配置，
  会自动生成一份默认配置到上述位置
- **优先级**：当前工作目录下的 `config.yaml` 优先于 `~/.bb-sync/` 里的（方便项目内覆盖）；
  `--config <路径>` 可以指定任意配置文件
- **环境变量**：整个运行时目录（配置、浏览器数据等）可用 `BB_SYNC_HOME` 重定向

## 配置优先级

一个配置项的值按以下顺序确定，**上面覆盖下面**：

```
1. 命令行参数      bb-sync run --root ~/University/courses
2. 环境变量        BB_SYNC_ROOT=~/University/courses
3. 配置文件        ~/.bb-sync/config.yaml
4. 内置默认值      root: ~/courses
```

环境变量名 = `BB_SYNC_` + 配置项名的大写形式，支持全部配置项：

Windows PowerShell：

```powershell
$env:BB_SYNC_ROOT = "~/University/courses"
$env:BB_SYNC_MAX_DEPTH = "2"
bb-sync run
```

macOS zsh / bash：

```bash
export BB_SYNC_ROOT="$HOME/University/courses"
export BB_SYNC_MAX_DEPTH=2
bb-sync run
```

自动更新检查不读取 config.yaml；如需在脚本 / CI 中关闭，可设置
`BB_SYNC_NO_UPDATE_CHECK=1`。

## 用命令行改配置（bb-sync config）

不想手动编辑 YAML 时，可以用 `config` 子命令直接读写配置文件（编辑会保留原有注释）：

```shell
bb-sync config path                            # 显示实际生效的配置文件路径
bb-sync config init                            # 生成一份默认配置（已存在则不覆盖）
bb-sync config show                            # 显示整份配置
bb-sync config get root                        # 读取某一项
bb-sync config set root ~/University/courses   # 修改默认下载目录（永久生效）
bb-sync config set root ~/University --no-sync-home # 只改当前生效文件
bb-sync config set include "[CSC5010, DDA5002]"     # 值含空格/列表时记得加引号
bb-sync config set course_dirs.CSC5010 CSC5010_AI   # 点号写法修改嵌套键
bb-sync config unset root                      # 删除某项（恢复内置默认值）
bb-sync config edit                            # 用系统编辑器打开配置文件
```

`config` 操作的是「实际生效」的那份配置：当前目录有 `config.yaml` 就改它，
否则改 `~/.bb-sync/config.yaml`；用 `--config <路径>` 可以显式指定别的文件。

修改或删除 `root`（默认下载目录）时，默认还会同步更新
`~/.bb-sync/config.yaml`，这样从其它目录运行 `bb-sync` 时也会使用新的默认目录。
若 `root` 是相对路径，会在同步前按当前配置文件的目录解析成绝对路径，避免换目录后
指向错误位置；只改当前生效文件可加 `--no-sync-home`。

加 `--json` 可让输出机器可读，例如 `bb-sync --json config get root`。

## 配置项一览

| 配置项 | 默认值 | 作用 |
| --- | --- | --- |
| `root` | `~/courses` | 课程资源下载根目录 |
| `include` | `all` | 同步哪些课程 |
| `course_dirs` | `{}` | 课程代码 → 本地文件夹名的映射 |
| `keywords` | 见下文 | 内容归类关键词 |
| `announcements` | `true` | 是否同步公告 |
| `max_depth` | `3` | 内容子文件夹递归深度 |

## root — 下载根目录

```yaml
root: ~/courses
```

- 支持 `~`（用户主目录）和相对路径；相对路径以 **配置文件所在目录** 为基准
- 每门课会在 `root` 下建一个课程文件夹（命名规则见 `course_dirs`）
- **命令行 `--root` 参数优先于这里的值**：`bb-sync run --root ~/University/courses`（仅本次有效）；
  要永久修改默认目录用 `bb-sync config set root ~/University/courses`。当前目录有项目配置时，
  它会同时同步到用户级配置，避免换目录后失效；只想改当前文件用 `--no-sync-home`

## include — 同步范围

```yaml
include: all                # 同步全部课程

include: [CSC5010, DDA5002] # 只同步列表里的课程代码
```

- `all`：同步 Blackboard 上的所有课程
- 列表：按课程代码过滤（课程代码即标题里的 `CSC5010` 这类编号），写错的代码会被忽略
- 命令行 `bb-sync run --course CSC5010`（可重复多次）优先于这里的值

## course_dirs — 课程文件夹命名

```yaml
course_dirs:
  CSC5010: CSC5010_AI
  DDA5002: DDA5002_Optimization
```

- 键是课程代码，值是本地文件夹名；未列出的课程自动命名为 `课程代码_标题关键词`
  （如 `MDS5122_Deep_Learning`）
- 已经在用的目录想保持原名不变，就把它显式写进这里
- 自动目录重名或已有其他课程标题的公告时，程序会给目录名加上 BB 课程 ID，例如 `TST1001_Writing_bb_12345_1`。以后单独同步该课程也会复用这个目录，原目录不搬迁。可通过 `bb-sync course list` 查看分配结果。
- 自定义映射造成最终路径冲突时，同步会在写课程文件前停止并提示调整 `course_dirs`。同一课程代码跨学期重名时可移除该映射，改用自动目录。

## keywords — 内容归类

下载的文件按 **标题关键词** 自动归入课程文件夹下的三个子目录：

```yaml
keywords:
  assignments: ["assignment", "assessment", "group project", "homework", "作业", "hw"]
  tutorials: ["tutorial", "lab", "实验", "指导", "recitation"]
  lectures: ["lecture", "课件", "讲义", "slides", "notes", "note"]
```

| 子目录 | 命中的文件归入 |
| --- | --- |
| `assignments/` | 作业类；且按 `hwN` 再建子文件夹（如 `hw1/`） |
| `tutorials/` | 实验/指导类 |
| `lectures/` | 其余全部（未命中任何关键词的兜底分类） |

- 匹配大小写不敏感；英文关键词按**整词**匹配（允许复数 `-s` / `-es` 以及紧跟数字，
  如 `hw1`、`lectures`），避免 `lab` 误命中 `Syllabus` 这类单词内部子串；中文关键词按包含匹配
- 匹配顺序：assignments → tutorials → lectures
- 优先看 **文件标题**，标题没命中再看 **内容区文件夹路径**（含父级子文件夹名称），
  都没命中归 `lectures/`
- 想让某类文件换目录，加关键词即可，比如把 `quiz` 归入 tutorials：
  `tutorials: [..., "quiz"]`

## announcements — 公告同步

```yaml
announcements: true
```

- `true`：每门课的公告写入课程目录下的 `announcements.md`
- `false`：跳过公告抓取（公告失败不影响主流程）

## max_depth — 递归深度

```yaml
max_depth: 3
```

- 抓取内容区时，下钻子文件夹的最大层数（1–10）
- `1` = 只下载内容区第一层的文件；课程内容嵌套很深时调大即可

## 完整示例

```yaml
root: ~/University/courses

include: [CSC5010, MDS5122]

course_dirs:
  CSC5010: AI
  MDS5122: DL

keywords:
  assignments: ["assignment", "assessment", "group project", "homework", "作业", "hw"]
  tutorials: ["tutorial", "lab", "实验", "指导"]
  lectures: ["lecture", "课件", "slides"]

announcements: true

max_depth: 2
```

## 常见问题

- **改了配置不生效** → 确认改的是实际生效的那份：当前目录和 `~/.bb-sync/` 可能各有一份，
  优先读当前目录的。`bb-sync config path` 可确认。
- **`--root` 和 `root` 都写了用哪个** → 命令行 `--root` 优先。
- **恢复默认配置** → 先运行 `bb-sync config path` 确认实际文件，再按需删除用户配置；下次运行会自动重新生成。当前目录存在 `config.yaml` 时，应先检查该文件，而不是只处理 `~/.bb-sync/`。
