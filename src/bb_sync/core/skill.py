"""把随包分发的 agent skill 安装到用户的 skills 目录。

wheel 安装不会执行任意 post-install 脚本，因此技能不能靠 ``uv tool install``
自动落盘。这里提供显式的安装 / 更新逻辑，由 ``bb-sync skill`` 子命令调用；
manifest 记录内容哈希，用来识别“已安装但被手改”或“包已升级但技能未更新”。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from bb_sync import __version__
from bb_sync.core.errors import NotFoundError, UsageError

SKILL_NAME = "bb-sync"
MANIFEST_NAME = ".bb-sync-skill.json"
_SKIP_PARTS = frozenset({"__pycache__", ".DS_Store"})


@dataclass(frozen=True)
class SkillStatus:
    """一次技能安装状态检查的结果。"""

    path: Path
    installed: bool
    managed: bool
    state: str  # missing / unmanaged / modified / outdated / up_to_date
    installed_version: str
    installed_hash: str
    bundled_version: str
    bundled_hash: str
    files: int

    def as_dict(self) -> dict[str, object]:
        return {
            "name": SKILL_NAME,
            "path": str(self.path),
            "installed": self.installed,
            "managed": self.managed,
            "state": self.state,
            "installed_version": self.installed_version,
            "installed_hash": self.installed_hash,
            "bundled_version": self.bundled_version,
            "bundled_hash": self.bundled_hash,
            "files": self.files,
        }


def default_skills_dir() -> Path:
    """返回默认的技能根目录（其下再放 ``bb-sync`` 文件夹）。"""
    return Path.home() / ".agents" / "skills"


def bundled_skill_dir() -> Path:
    """返回 wheel 或标准仓库布局里随包分发的技能目录。"""
    package_root = Path(__file__).resolve().parents[1]
    wheel_skill = package_root / "skills" / SKILL_NAME
    if (wheel_skill / "SKILL.md").is_file():
        return wheel_skill
    return package_root.parents[1] / "skills" / SKILL_NAME


def target_dir(skills_dir: Path | None = None) -> Path:
    """返回某个技能根目录下的 bb-sync 技能路径。"""
    root = (skills_dir or default_skills_dir()).expanduser().resolve()
    return root / SKILL_NAME


def _skill_files(root: Path) -> list[Path]:
    """列出技能目录里的普通文件；跳过 manifest 和缓存文件。"""
    if not root.is_dir():
        return []
    return sorted(
        path
        for path in root.rglob("*")
        if path.is_file()
        and path.name != MANIFEST_NAME
        and not any(part in _SKIP_PARTS for part in path.relative_to(root).parts)
    )


def hash_tree(root: Path) -> tuple[str, list[str]]:
    """计算技能内容哈希（相对路径 + 文件字节），返回哈希与文件清单。"""
    digest = hashlib.sha256()
    names: list[str] = []
    for path in _skill_files(root):
        relative = path.relative_to(root).as_posix()
        names.append(relative)
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest(), names


def _manifest_path(root: Path) -> Path:
    return root / MANIFEST_NAME


def _load_manifest(root: Path) -> dict[str, Any] | None:
    path = _manifest_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def inspect_skill(skills_dir: Path | None = None) -> SkillStatus:
    """检查已安装技能与包内技能是否一致。"""
    source = bundled_skill_dir()
    bundled_hash = hash_tree(source)[0]
    dest = target_dir(skills_dir)

    if not dest.is_dir():
        return SkillStatus(
            path=dest,
            installed=False,
            managed=False,
            state="missing",
            installed_version="",
            installed_hash="",
            bundled_version=__version__,
            bundled_hash=bundled_hash,
            files=0,
        )

    current_hash, current_files = hash_tree(dest)
    manifest = _load_manifest(dest)
    if manifest is None:
        return SkillStatus(
            path=dest,
            installed=True,
            managed=False,
            state="unmanaged",
            installed_version="",
            installed_hash=current_hash,
            bundled_version=__version__,
            bundled_hash=bundled_hash,
            files=len(current_files),
        )

    installed_hash = str(manifest.get("hash") or "")
    if installed_hash and current_hash != installed_hash:
        state = "modified"
    elif current_hash == bundled_hash:
        state = "up_to_date"
    else:
        state = "outdated"
    return SkillStatus(
        path=dest,
        installed=True,
        managed=True,
        state=state,
        installed_version=str(manifest.get("version") or ""),
        installed_hash=current_hash,
        bundled_version=__version__,
        bundled_hash=bundled_hash,
        files=len(current_files),
    )


def _remove_managed_tree(dest: Path, skills_dir: Path) -> None:
    """只删除目标技能目录；先校验路径确实位于指定 skills 根目录下。"""
    if not dest.exists() and not dest.is_symlink():
        return
    root = skills_dir.resolve()
    if dest.name != SKILL_NAME or dest.resolve().parent != root:
        raise UsageError(
            f"拒绝删除不安全的技能路径：{dest}",
            "确认 --dir 指向的是技能根目录，而不是技能目录本身或其他位置",
        )
    if dest.is_symlink():
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)
    else:
        dest.unlink()


def install_skill(skills_dir: Path | None = None, *, force: bool = False) -> SkillStatus:
    """安装或更新技能；默认不覆盖用户手改或非 bb-sync 管理的目录。"""
    source = bundled_skill_dir()
    if not (source / "SKILL.md").is_file():
        raise NotFoundError(
            f"包内没有找到技能文件：{source}",
            "这是安装包问题；请重新安装 bb-sync，或到项目 Issue 反馈",
        )

    root = (skills_dir or default_skills_dir()).expanduser().resolve()
    dest = root / SKILL_NAME
    current = inspect_skill(root)
    if current.installed:
        if not current.managed and not force:
            raise UsageError(
                f"目标已存在且不是 bb-sync 管理的技能：{dest}",
                "换一个 --dir，或确认后加 --force 覆盖",
            )
        if current.state == "modified" and not force:
            raise UsageError(
                f"已安装技能被手动修改过：{dest}",
                "确认不需要保留修改后，加 --force 再更新",
            )

    root.mkdir(parents=True, exist_ok=True)
    _remove_managed_tree(dest, root)
    shutil.copytree(
        source,
        dest,
        ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"),
    )

    content_hash, files = hash_tree(source)
    manifest = {
        "name": SKILL_NAME,
        "version": __version__,
        "hash": content_hash,
        "files": files,
        "installed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    _manifest_path(dest).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return inspect_skill(root)


def update_skill(skills_dir: Path | None = None, *, force: bool = False) -> SkillStatus:
    """更新一个已经安装的技能；未安装时提示先 install。"""
    current = inspect_skill(skills_dir)
    if not current.installed:
        raise NotFoundError(
            f"技能尚未安装：{current.path}",
            "先运行 bb-sync skill install",
        )
    return install_skill(skills_dir, force=force)


def ensure_skill(skills_dir: Path | None = None) -> bool:
    """确保技能已安装且与包内版本一致；失败时不覆盖手改或非管理目录。"""
    current = inspect_skill(skills_dir)
    if not current.installed:
        install_skill(skills_dir)
        return True
    if current.managed and current.state == "outdated":
        update_skill(skills_dir)
        return True
    return False


__all__ = [
    "MANIFEST_NAME",
    "SKILL_NAME",
    "SkillStatus",
    "bundled_skill_dir",
    "default_skills_dir",
    "ensure_skill",
    "hash_tree",
    "inspect_skill",
    "install_skill",
    "target_dir",
    "update_skill",
]
