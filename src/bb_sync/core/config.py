"""配置模型与加载：Pydantic 校验 + 四层优先级。

优先级（高 → 低），对齐成熟 CLI 的惯例::

    1. CLI 参数      bb-sync run --root ~/University/courses
    2. 环境变量      BB_SYNC_ROOT=~/University/courses
    3. 配置文件      ~/.bb-sync/config.yaml
    4. 内置默认值    DEFAULT_CONFIG 同源

配置文件位置解析：``--config`` 显式指定 > 当前目录 config.yaml > ``~/.bb-sync/config.yaml``。
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from bb_sync import paths
from bb_sync.core.errors import ConfigError

#: 环境变量前缀，如 ``BB_SYNC_ROOT``、``BB_SYNC_MAX_DEPTH``
ENV_PREFIX = "BB_SYNC_"

DEFAULT_KEYWORDS: dict[str, list[str]] = {
    "assignments": ["assignment", "assessment", "group project", "homework", "作业", "hw"],
    "tutorials": ["tutorial", "lab", "实验", "指导", "recitation"],
    "lectures": ["lecture", "课件", "讲义", "slides", "notes", "note"],
}


def parse_weight_value(value: Any, *, label: str = "权重") -> float:
    """把配置 / 权重文件里的百分比解析成浮点数，接受 ``30``、``30.5`` 与 ``"30%"``。

    拒绝布尔值、非数字、负数与超过 100 的值；``label`` 用于报错时指出具体键。
    """
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是 0-100 的数字，不能是布尔值")
    if isinstance(value, str):
        text = value.strip().replace("％", "%")
        if text.endswith("%"):
            text = text[:-1].strip()
        try:
            number = float(text)
        except ValueError as exc:
            raise ValueError(f"{label} 必须是 0-100 的数字，当前为 {value!r}") from exc
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        raise ValueError(f"{label} 必须是 0-100 的数字，当前为 {value!r}")
    if not math.isfinite(number) or number < 0 or number > 100:
        raise ValueError(f"{label} 必须在 0-100 之间，当前为 {value!r}")
    return number


class Settings(BaseModel):
    """bb-sync 全部可配置项。"""

    root: str = "~/courses"
    """课程资源根目录，支持 ``~`` 与相对路径（相对路径以配置文件所在目录为基准）。"""

    include: Literal["all"] | list[str] = "all"
    """同步哪些课程：``all`` 或课程代码列表。"""

    retired: list[str] = Field(default_factory=list)
    """已退役课程列表（课程代码或标题，独立于 include，默认同步与待办时跳过）。"""

    stale_days: int = Field(default=30, ge=0)
    """连续多少天无更新且无未到期任务时提示可退役（0 表示关闭提醒）。"""

    course_dirs: dict[str, str] = Field(default_factory=dict)
    """课程代码 → 本地文件夹名的显式映射。"""

    keywords: dict[str, list[str]] = Field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_KEYWORDS.items()}
    )
    """内容归类关键词。"""

    announcements: bool = True
    """是否同步公告到 ``announcements.md``。"""

    max_depth: int = Field(default=3, ge=1, le=10)
    """内容子文件夹递归最大深度。"""

    weights: dict[str, dict[str, float]] = Field(default_factory=dict)
    """课程代码 → 手动权重表（类别 / 关键词 → 百分比），供 ``bb-sync grades`` 估算。"""

    model_config = {"extra": "ignore"}

    @field_validator("include", mode="before")
    @classmethod
    def _normalize_include(cls, v: Any) -> Any:
        """允许 ``include: CSC5010`` 这类单个标量写法。"""
        if v is None:
            return "all"
        if isinstance(v, str) and v.lower() != "all":
            return [v]
        return v

    @field_validator("retired", mode="before")
    @classmethod
    def _normalize_retired(cls, v: Any) -> Any:
        """允许 ``retired:`` 空值或单个标量写法，并清理元素首尾空白。"""
        if v is None:
            return []
        if isinstance(v, str):
            text = v.strip()
            return [text] if text else []
        if isinstance(v, list):
            cleaned: list[Any] = []
            for item in v:
                if isinstance(item, str):
                    text = item.strip()
                    if text:
                        cleaned.append(text)
                else:
                    cleaned.append(item)
            return cleaned
        return v

    @field_validator("stale_days", mode="before")
    @classmethod
    def _reject_bool_stale_days(cls, v: Any) -> Any:
        """拒绝把布尔值误当整数（Python 中 bool 是 int 子类）。"""
        if isinstance(v, bool):
            raise ValueError("stale_days 必须是非负整数")
        return v

    @field_validator("course_dirs", mode="before")
    @classmethod
    def _normalize_course_dirs(cls, v: Any) -> Any:
        """``course_dirs:`` 写成空值时归一为 ``{}``。"""
        return v or {}

    @field_validator("weights", mode="before")
    @classmethod
    def _normalize_weights(cls, v: Any) -> Any:
        """校验 ``weights``：课程代码 → 类别 → 百分比，支持 ``"30%"`` 写法。

        配置里的权重只做形状与范围校验；合计是否为 100% 由 ``grades`` 运行时提示，
        不在这里阻断（有些课程允许附加分或只关心部分类别）。
        """
        if v is None:
            return {}
        if not isinstance(v, Mapping):
            raise ValueError("weights 必须是「课程代码 → 类别 → 百分比」的映射")
        normalized: dict[str, dict[str, float]] = {}
        for raw_course, raw_categories in v.items():
            course = str(raw_course or "").strip().upper()
            if not course:
                raise ValueError("weights 的课程代码不能为空")
            if raw_categories is None:
                normalized[course] = {}
                continue
            if not isinstance(raw_categories, Mapping):
                raise ValueError(f"weights.{course} 必须是「类别 → 百分比」的映射")
            categories: dict[str, float] = {}
            for raw_name, raw_weight in raw_categories.items():
                name = str(raw_name or "").strip()
                if not name:
                    raise ValueError(f"weights.{course} 的类别名不能为空")
                categories[name] = parse_weight_value(raw_weight, label=f"weights.{course}.{name}")
            normalized[course] = categories
        return normalized

    def resolve_root(self, config_path: Path | None = None) -> Path:
        """把 ``root`` 解析为绝对路径（支持 ``~`` 与相对路径）。"""
        raw = Path(self.root).expanduser()
        if raw.is_absolute():
            return raw
        base = config_path.parent if config_path else Path.cwd()
        return (base / raw).resolve()


def config_target(explicit: str | None = None) -> Path:
    """配置文件位置：``--config`` > 当前目录 config.yaml > ``~/.bb-sync/``。"""
    if explicit:
        return Path(explicit).expanduser()
    return paths.find_config_file()


#: 首次运行自动生成的默认配置（带注释，供用户手改）
DEFAULT_CONFIG_TEXT = """\
# bb-sync 配置（首次运行自动生成，可按需修改）
# 也可用命令修改：bb-sync config set root <目录>

# 课程资源根目录（支持 ~ 和相对路径）
root: ~/courses

# 同步哪些课程：all = 全部，或列表如 [CSC5010, DDA5002]
include: all

# 已退役的课程列表（如 [CSC1001, MAT1001]）：默认同步与待办时跳过，不删除本地文件
retired: []

# 课程连续多少天无更新且无未到期任务时提示可退役（0 = 关闭提醒）
stale_days: 30

# 课程代码 -> 本地文件夹名 的显式映射（未列出的自动命名）
course_dirs: {}

# 内容归类关键词：先匹配 assignments，再 tutorials，其余归 lectures
keywords:
  assignments: ["assignment", "assessment", "group project", "homework", "作业", "hw"]
  tutorials: ["tutorial", "lab", "实验", "指导", "recitation"]
  lectures: ["lecture", "课件", "讲义", "slides", "notes", "note"]

# 公告是否同步（写入课程目录 announcements.md）
announcements: true

# 内容子文件夹递归深度（1 = 只下内容区第一层）
max_depth: 3

# 成绩手动权重（可选）：课程代码 -> 类别/关键词 -> 百分比
# 供 bb-sync grades 估算加权成绩，例如：
# weights:
#   CSC5010:
#     Homework: 30
#     Midterm: 20
#     Project: 50
weights: {}
"""


def ensure_config_file(path: Path) -> bool:
    """配置文件不存在时落一份默认配置；返回是否新建。"""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
    return True


def parse_config(text: str, path: Path) -> dict[str, Any]:
    """解析 YAML 文本，校验顶层为映射；语法错误或非映射抛 :class:`ConfigError`。"""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"配置文件格式错误：{path}", str(exc)) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是映射：{path}")
    return data


def validate_settings(layers: Mapping[str, Any], path: Path) -> Settings:
    """用 :class:`Settings` 校验合并后的配置字典，失败转成 :class:`ConfigError`。"""
    try:
        return Settings.model_validate(layers)
    except ValidationError as exc:
        raise ConfigError(f"配置项校验失败：{path}", _format_validation_error(exc)) from exc


def read_raw(path: Path) -> dict[str, Any]:
    """读取 YAML 原文；文件缺失或语法错误抛 :class:`ConfigError`。"""
    if not path.exists():
        raise ConfigError(f"配置文件不存在：{path}", "运行 bb-sync config init 生成默认配置")
    return parse_config(path.read_text(encoding="utf-8"), path)


def _parse_env_value(key: str, field_name: str, raw: str) -> Any:
    """按目标字段类型解析环境变量值。

    纯 ``str`` 字段（如 ``root``）保留原始字符串，避免路径或特殊字符被 YAML 误解析；
    其余字段（列表、映射、布尔、整数等）按 YAML 解析，与配置文件写法保持一致。
    """
    field = Settings.model_fields[field_name]
    if field.annotation is str:
        return raw
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"环境变量 {key} 格式错误：{raw!r}", str(exc)) from exc


def _env_overrides() -> dict[str, Any]:
    """收集 ``BB_SYNC_*`` 环境变量（键名小写，下划线保留）。"""
    out: dict[str, Any] = {}
    for key, raw in os.environ.items():
        if not key.startswith(ENV_PREFIX):
            continue
        name = key[len(ENV_PREFIX) :].lower()
        if name in Settings.model_fields:
            out[name] = _parse_env_value(key, name, raw)
    return out


def load_or_init_settings(
    explicit: str | None = None,
    *,
    cli_overrides: dict[str, Any] | None = None,
) -> tuple[Settings, Path, bool]:
    """加载配置；未显式指定 ``--config`` 且配置文件缺失时自动生成默认配置。

    返回 ``(Settings, 实际配置文件路径, 是否本次新建了默认配置)``。
    显式传入 ``--config`` 但目标文件不存在时直接抛出 :class:`ConfigError`。
    """
    target = config_target(explicit)
    created = False
    if not target.exists():
        if explicit:
            raise ConfigError(
                f"未找到配置文件：{target}", "检查 --config 路径，或省略该参数用默认配置"
            )
        created = ensure_config_file(target)
    settings, config_path = load_settings(target, cli_overrides=cli_overrides)
    return settings, config_path, created


def load_settings(
    path: Path | None = None,
    *,
    cli_overrides: dict[str, Any] | None = None,
) -> tuple[Settings, Path]:
    """按四层优先级加载配置，返回 ``(Settings, 实际配置文件路径)``。

    ``cli_overrides`` 里的 ``None`` 值会被忽略，方便直接传 argparse/Typer 的可选参数。
    """
    path = path or config_target()
    layers: dict[str, Any] = {}
    if path.exists():
        layers.update(read_raw(path))
    layers.update(_env_overrides())
    if cli_overrides:
        layers.update({k: v for k, v in cli_overrides.items() if v is not None})

    settings = validate_settings(layers, path)
    return settings, path


def _format_validation_error(exc: ValidationError) -> str:
    """把 Pydantic 报错压成人类可读的单行提示。"""
    parts = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err["loc"]) or "(顶层)"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def dump_settings(settings: Settings) -> dict[str, Any]:
    """导出为可 JSON/YAML 序列化的普通字典。"""
    return settings.model_dump(mode="json")


__all__ = [
    "DEFAULT_CONFIG_TEXT",
    "DEFAULT_KEYWORDS",
    "ENV_PREFIX",
    "Settings",
    "config_target",
    "dump_settings",
    "ensure_config_file",
    "load_or_init_settings",
    "load_settings",
    "parse_config",
    "parse_weight_value",
    "read_raw",
    "validate_settings",
]
