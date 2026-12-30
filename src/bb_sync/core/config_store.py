"""用 YAML 节点定位配置项，只编辑目标行或行内片段，保留其他键和注释。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from bb_sync.core.config import DEFAULT_CONFIG_TEXT, parse_config, validate_settings
from bb_sync.core.errors import ConfigError, NotFoundError


def _document(lines: list[str]) -> MappingNode | None:
    """只解析结构。旧版误写的 include: {} 等值应允许用户直接修复。"""
    try:
        root = yaml.compose("\n".join(lines) + "\n", Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        raise ConfigError("配置文件格式错误", str(exc)) from exc
    if root is not None and not isinstance(root, MappingNode):
        raise ConfigError("配置文件顶层必须是映射")
    return root


def _find(mapping: MappingNode, key: str) -> int | None:
    """仅在当前层查找，避免误改未知配置中的同名键。"""
    found = None
    for i, (name, value) in enumerate(mapping.value):
        if not isinstance(name, ScalarNode) or name.value != key:
            continue
        if found is not None or value.start_mark.index < name.end_mark.index:
            raise ConfigError(f"配置键 {key} 重复或使用了别名，请用 config edit 修改")
        found = i
    return found


def _last_line(lines: list[str], value: Node) -> int:
    """块式集合的结束标记可能落在下一键上，跳过末项后的空行和注释。"""
    end = value.end_mark
    if isinstance(value, MappingNode | SequenceNode) and not value.flow_style:
        last = end.line - 1
        while last > value.start_mark.line and (
            not lines[last].strip() or lines[last].lstrip().startswith("#")
        ):
            last -= 1
        return last
    return end.line - int(end.column == 0)


def _comments(lines: list[str], start: int, last: int) -> dict[int, str]:
    """YAML 扫描器跳过注释。只取每行末个标记后的尾注，避免误读引号里的 #。"""
    if not any("#" in line for line in lines[start : last + 1]):
        return {}
    ends: dict[int, int] = {}
    for token in yaml.scan("\n".join(lines) + "\n", Loader=yaml.SafeLoader):
        if token.start_mark.line > last:
            break
        if token.end_mark.index > token.start_mark.index:
            ends[token.end_mark.line] = token.end_mark.column
    result: dict[int, str] = {}
    for row in range(start, last + 1):
        tail = lines[row][ends.get(row, 0) :]
        if tail.lstrip().startswith("#"):
            result[row] = tail
    return result


def _replace_block(lines: list[str], name: ScalarNode, value: Node, raw: str | None) -> None:
    """整体移除旧值（含多行列表），保留行内注释、独立注释及空行。"""
    start, last = name.start_mark.line, _last_line(lines, value)
    line = lines[start]
    comments = _comments(lines, start, last)
    replacement = []
    if raw is not None:
        colon = line.index(":", name.end_mark.column)
        suffix = comments.pop(start, "")
        replacement.append(line[: colon + 1] + (f" {raw}" if raw else "") + suffix)
    for row in range(start, last + 1):
        if not lines[row].strip() or lines[row].lstrip().startswith("#"):
            replacement.append(lines[row])
        elif row in comments:
            replacement.append(line[: name.start_mark.column] + comments[row].lstrip())
    lines[start : last + 1] = replacement


def _flow_comma(text: str, start: int, end: int) -> int | None:
    """只匹配行内映射的分隔符，跳过注释中的逗号。"""
    for token in yaml.scan(text, Loader=yaml.SafeLoader):
        pos = token.start_mark.index
        if pos >= end:
            break
        if pos >= start and isinstance(token, yaml.tokens.FlowEntryToken):
            return pos
    return None


def _edit_flow(
    lines: list[str], mapping: MappingNode, index: int | None, key: str, raw: str | None
) -> None:
    """行内映射仅修改目标片段，不能展开整个映射而丢掉兄弟项。"""
    text = "\n".join(lines) + "\n"
    entries = mapping.value
    if index is None:
        if entries:
            start = entries[-1][1].end_mark.index
            replacement = f", {key}: {raw}"
        else:
            start = mapping.start_mark.index + 1
            replacement = f"{key}: {raw}"
        end = start
    else:
        name, value = entries[index]
        start, end = value.start_mark.index, value.end_mark.index
        if raw is not None:
            replacement = raw
        else:
            start = name.start_mark.index
            replacement = ""
            if index + 1 < len(entries):
                right = entries[index + 1][0].start_mark.index
            else:
                right = mapping.end_mark.index
            # 先找值后的分隔符（包括尾逗号），末项没有尾逗号时改删前一个。
            comma = _flow_comma(text, end, right)
            if comma is not None:
                replacement, end = text[end:comma], comma + 1
            elif index:
                comma = _flow_comma(text, entries[index - 1][1].end_mark.index, start)
                if comma is not None:
                    replacement, start = text[comma + 1 : start], comma
    lines[:] = (text[:start] + replacement + text[end:]).splitlines()


def _edit(
    lines: list[str], mapping: MappingNode | None, key: str, raw: str | None, *, parent: str = ""
) -> None:
    index = _find(mapping, key) if mapping else None
    if index is None and raw is None:
        path = f"{parent}.{key}" if parent else key
        raise NotFoundError(f"配置里没有：{path}")
    if not parent and key == "course_dirs" and raw is None:
        # 兼容已有目录映射的清空格式。其他顶层键删除后由 Settings 恢复各自默认值。
        raw = "{}"
    if mapping and mapping.flow_style:
        _edit_flow(lines, mapping, index, key, raw)
    elif mapping and index is not None:
        name, value = mapping.value[index]
        _replace_block(lines, name, value, raw)
    elif mapping and parent:
        indent = " " * mapping.start_mark.column
        lines.insert(_last_line(lines, mapping) + 1, f"{indent}{key}: {raw}")
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"{key}: {raw}")


def set_top_level(lines: list[str], key: str, raw: str) -> None:
    """替换顶层键的完整值，键不存在则追加。"""
    _edit(lines, _document(lines), key, raw)


def unset_top_level(lines: list[str], key: str) -> None:
    """移除顶层键，恢复该配置项的默认值。"""
    _edit(lines, _document(lines), key, None)


def _edit_nested(lines: list[str], parent: str, child: str, raw: str | None) -> None:
    root = _document(lines)
    index = _find(root, parent) if root else None
    node = root.value[index][1] if root and index is not None else None
    if isinstance(node, MappingNode) and node.value:
        if raw is None and len(node.value) == 1 and _find(node, child) is not None:
            # 删除最后一个子键时不能留下空的 keywords:（YAML null）。
            _edit(lines, root, parent, None)
        else:
            _edit(lines, node, child, raw, parent=parent)
        return
    if raw is None:
        raise NotFoundError(f"配置里没有：{parent}.{child}")
    if node and not isinstance(node, MappingNode) and node.tag != "tag:yaml.org,2002:null":
        raise ConfigError(f"{parent} 的值不是映射，无法设置子键 {child}")
    if root and root.flow_style:
        _edit(lines, root, parent, f"{{{child}: {raw}}}")
        return
    if root and index is not None:
        start = root.value[index][0].start_mark.line
        _edit(lines, root, parent, "")
    else:
        if lines and lines[-1].strip():
            lines.append("")
        start = len(lines)
        lines.append(f"{parent}:")
    lines.insert(start + 1, f"  {child}: {raw}")


def set_nested(lines: list[str], parent: str, child: str, raw: str) -> None:
    """在顶层映射下写入子键。"""
    _edit_nested(lines, parent, child, raw)


def unset_nested(lines: list[str], parent: str, child: str) -> None:
    """移除顶层映射下的子键。"""
    _edit_nested(lines, parent, child, None)


def parse_value(raw: str) -> object:
    """把命令行传入的字符串按 YAML 标量解析，并拒绝映射（引导用点号写法）。"""
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"值不是合法的 YAML：{raw}", str(exc)) from exc
    if isinstance(parsed, dict):
        raise ConfigError(
            "set 不支持映射值；嵌套键请用点号写法",
            "例如：bb-sync config set course_dirs.CSC5010 CSC5010_AI",
        )
    return parsed


@dataclass(frozen=True)
class ConfigEdit:
    """已通过校验的单份配置。同步 root 时，先准备两份再写入。"""

    path: Path
    text: str
    action: str

    def write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(self.text, encoding="utf-8")


def prepare_edit(path: Path, key: str, raw: str | None, *, create: bool = False) -> ConfigEdit:
    """对内存副本做行级编辑，按磁盘值校验，避免环境变量掩盖错误。"""
    if path.exists():
        original = path.read_text(encoding="utf-8")
    elif create and raw is not None:
        original = DEFAULT_CONFIG_TEXT
    else:
        raise ConfigError(f"配置文件不存在：{path}", "运行 bb-sync config init 生成默认配置")

    lines = original.splitlines()
    if raw is not None:
        parse_value(raw)
        # 空目录映射兼容旧文件里的 null，但不能让 false、[] 等值覆盖用户目录。
        if key in {"course_dirs", "keywords"}:
            raise ConfigError(f"{key} 是映射，请用点号设置子键或用 unset 恢复默认值")
    parent, dot, child = key.partition(".")
    if dot:
        _edit_nested(lines, parent, child, raw)
    else:
        _edit(lines, _document(lines), key, raw)

    text = "\n".join(lines) + "\n"
    validate_settings(parse_config(text, path), path)
    action = f"已移除 {key}" if raw is None else f"{key} = {raw}"
    return ConfigEdit(path, text, action)


def apply_to_file(path: Path, key: str, raw: str | None) -> str:
    """对已有文件执行 set 或 unset，返回操作描述。"""
    edit = prepare_edit(path, key, raw)
    edit.write()
    return edit.action


__all__ = [
    "ConfigEdit",
    "apply_to_file",
    "prepare_edit",
    "parse_value",
    "set_nested",
    "set_top_level",
    "unset_nested",
    "unset_top_level",
]
