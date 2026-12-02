# due-item-reconciliation Specification

## Purpose
把 Blackboard To Do 模块与公告两个来源的待办对账成一份清单：日期与类型取 To Do，来源之间的叫法分歧保留并显式呈现给用户，而不是静默丢弃其中一方。

## Requirements

### Requirement: 同一事件的公告条目作为别名保留

当 To Do 条目与公告条目属于同一课程、同一天且指向同一件事时，合并结果 SHALL 保留 To Do 条目的日期与类型，并 SHALL 记录公告条目的标题作为别名。

#### Scenario: 编号冲突时保留公告标题

- **WHEN** To Do 条目为 `Assignment 5`、日期 `2026-11-13`，公告条目为 `Homework assignment 4`、同日
- **THEN** 合并结果为一条待办，日期 `2026-11-13`，标题 `Assignment 5`，别名包含 `Homework assignment 4`

#### Scenario: 没有对应 To Do 时公告条目直接补入

- **WHEN** 公告推断出 `2026-11-15` 的作业截止，而 To Do 模块没有当天条目
- **THEN** 清单中出现一条独立待办，日期 `2026-11-15`，无别名

### Requirement: 仅在实质分歧时标注

系统 SHALL 把待办标题归一为「编号 + 主题词集合」后比较，只在编号不同、或双方编号相同但主题矛盾时标记分歧；纯措辞差异 SHALL NOT 标记。

#### Scenario: 措辞差异不标记

- **WHEN** To Do 条目为 `HW4`，公告条目为 `Homework assignment 4`，同日
- **THEN** 合并结果不产生别名标注

#### Scenario: 编号不同标记分歧

- **WHEN** To Do 条目为 `Assignment 5`，公告条目为 `Homework assignment 4`，同日
- **THEN** 合并结果带有一个分歧标记

### Requirement: due.md 渲染显式标注来源分歧

`due.md` 中带别名的条目 SHALL 在标题后追加 `（公告称 <别名>）`，且文件头部 SHALL 说明该括号的含义。

#### Scenario: 冲突条目渲染

- **WHEN** 待办标题为 `Assignment 5`，别名为 `Homework assignment 4`，日期 `2026-11-13`
- **THEN** `due.md` 该行包含 `Assignment 5（公告称 Homework assignment 4）`

### Requirement: 别名不影响勾选状态

完成状态的签名 SHALL 只由「日期 + 课程 + 基础标题」构成，别名出现、消失或变化 SHALL NOT 改变条目的完成状态。

#### Scenario: 公告措辞变化后已完成仍为已完成

- **WHEN** 上一版 `due.md` 中 `Assignment 5（公告称 Homework assignment 4）` 已标记为 `[x]`，本次同步别名消失
- **THEN** 新生成的行仍为 `[x]`

### Requirement: 来源分歧在运行时可观测

`bb-sync due` 与 `bb-sync run` SHALL 在运行汇总中报告本次发现的分歧条目数量；终端的待办明细行 SHOULD 在标题后标注公告里的另一种叫法；机器可读输出 SHALL 为每个条目提供别名列表。

#### Scenario: 终端汇总提示分歧

- **WHEN** 本次同步产生 1 条带别名的待办
- **THEN** 终端汇总包含「发现 1 处来源分歧」类提示

#### Scenario: 待办明细标注分歧

- **WHEN** `bb-sync run` 打印待办明细，其中一条标题为 `Assignment 5`、别名为 `Homework assignment 4`
- **THEN** 该行标题显示为 `Assignment 5（公告称 Homework assignment 4）`

#### Scenario: JSON 输出包含别名

- **WHEN** 以 `--json` 运行时存在带别名的待办
- **THEN** 该条目的 JSON 对象包含非空的 `aliases` 数组

### Requirement: 手动维护内容不被同步覆盖

`due.md` 的生成区 SHALL 由 `<!-- bb-sync:begin -->` 与 `<!-- bb-sync:end -->` 标记；
同步 SHALL 只替换标记之间的内容，标记之外的手动待办、笔记和完成记录 SHALL 原样保留。
旧版没有标记的文件首次迁移时，系统 SHALL 剔除生成行并保留其余手写内容。

#### Scenario: 手写章节跨次同步保留

- **WHEN** 用户在生成区之外写了 `## 我的笔记` 和一条手动待办
- **THEN** 下一次同步后该章节和手动待办仍然存在，且只出现一次

#### Scenario: 旧版文件首次迁移

- **WHEN** 上一版 `due.md` 没有生成区标记，同时包含同步生成的标准待办行和手写章节
- **THEN** 新文件保留手写章节，不复制旧的标准待办行，也不重复生成分组标题

### Requirement: 手写完成记录可认回本次待办

同步 SHALL 从上一版 `due.md` 的所有 `[x]` 行中提取「课程 + 标题」，并按课程代码、
作业 / 考试编号或主题词与本次待办匹配；命中的待办 SHALL 渲染为 `[x]`，不得重新变成
未完成。匹配 SHALL 区分作业编号与测验 / 考试编号，避免 `Homework 2` 和 `Quiz 2` 互相误认。

#### Scenario: 手写的完成项保住生成条目

- **WHEN** 上一版手写记录为 `[x] … DDA5002 Homework 5（已提前完成）`，本次 To Do 仍返回 `Homework assignment 5`
- **THEN** 本次生成的行为 `- [x]`，且不重复列出一条未完成
