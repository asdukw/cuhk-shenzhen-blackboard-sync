"""``bb-sync skill`` 的离线测试：打包内容、安装、更新与手改保护。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from bb_sync.core import skill
from bb_sync.core.errors import NotFoundError, UsageError


def test_bundled_skill_contains_entrypoint_and_metadata() -> None:
    source = skill.bundled_skill_dir()
    assert (source / "SKILL.md").is_file()
    assert (source / "agents" / "openai.yaml").is_file()


def test_bundled_skill_uses_repository_standard_path() -> None:
    expected = Path(__file__).resolve().parents[1] / "skills" / "bb-sync"
    assert skill.bundled_skill_dir() == expected


def test_install_skill_copies_manifest_and_reports_up_to_date(tmp_path) -> None:
    skills_dir = tmp_path / "skills"

    missing = skill.inspect_skill(skills_dir)
    assert missing.state == "missing"
    assert missing.files == 0
    installed = skill.install_skill(skills_dir)

    assert installed.installed
    assert installed.managed
    assert installed.state == "up_to_date"
    assert installed.path == skills_dir / "bb-sync"
    assert (installed.path / "SKILL.md").read_text(encoding="utf-8").startswith("---")
    assert (installed.path / skill.MANIFEST_NAME).is_file()
    assert skill.inspect_skill(skills_dir).state == "up_to_date"


def test_modified_skill_requires_force(tmp_path) -> None:
    skills_dir = tmp_path / "skills"
    installed = skill.install_skill(skills_dir)
    (installed.path / "SKILL.md").write_text("local edit", encoding="utf-8")

    assert skill.inspect_skill(skills_dir).state == "modified"
    with pytest.raises(UsageError):
        skill.install_skill(skills_dir)

    repaired = skill.install_skill(skills_dir, force=True)
    assert repaired.state == "up_to_date"
    assert "name: bb-sync" in (repaired.path / "SKILL.md").read_text(encoding="utf-8")


def test_unmanaged_directory_requires_force(tmp_path) -> None:
    skills_dir = tmp_path / "skills"
    dest = skills_dir / "bb-sync"
    dest.mkdir(parents=True)
    (dest / "note.txt").write_text("keep me", encoding="utf-8")

    assert skill.inspect_skill(skills_dir).state == "unmanaged"
    with pytest.raises(UsageError):
        skill.install_skill(skills_dir)

    installed = skill.install_skill(skills_dir, force=True)
    assert installed.state == "up_to_date"
    assert not (installed.path / "note.txt").exists()


def test_update_requires_an_existing_install(tmp_path) -> None:
    skills_dir = tmp_path / "skills"

    with pytest.raises(NotFoundError):
        skill.update_skill(skills_dir)

    skill.install_skill(skills_dir)
    assert skill.update_skill(skills_dir).state == "up_to_date"


def test_status_detects_outdated_and_update_refreshes(tmp_path, monkeypatch) -> None:
    source = tmp_path / "bundled" / "bb-sync"
    shutil.copytree(skill.bundled_skill_dir(), source)
    monkeypatch.setattr(skill, "bundled_skill_dir", lambda: source)
    skills_dir = tmp_path / "skills"
    skill.install_skill(skills_dir)

    skill_file = source / "SKILL.md"
    skill_file.write_text(skill_file.read_text(encoding="utf-8") + "\n更新标记\n", encoding="utf-8")
    assert skill.inspect_skill(skills_dir).state == "outdated"

    updated = skill.update_skill(skills_dir)
    assert updated.state == "up_to_date"
    assert "更新标记" in (updated.path / "SKILL.md").read_text(encoding="utf-8")


def test_ensure_skill_installs_when_missing(tmp_path) -> None:
    skills_dir = tmp_path / "skills"

    assert skill.ensure_skill(skills_dir) is True
    assert skill.inspect_skill(skills_dir).state == "up_to_date"
    assert skill.ensure_skill(skills_dir) is False


def test_ensure_skill_updates_outdated_managed_copy(tmp_path, monkeypatch) -> None:
    source = tmp_path / "bundled" / "bb-sync"
    shutil.copytree(skill.bundled_skill_dir(), source)
    monkeypatch.setattr(skill, "bundled_skill_dir", lambda: source)
    skills_dir = tmp_path / "skills"
    skill.install_skill(skills_dir)

    assert skill.ensure_skill(skills_dir) is False
    skill_file = source / "SKILL.md"
    skill_file.write_text(
        skill_file.read_text(encoding="utf-8") + "\n自动更新标记\n", encoding="utf-8"
    )

    assert skill.ensure_skill(skills_dir) is True
    assert skill.inspect_skill(skills_dir).state == "up_to_date"
    assert skill.ensure_skill(skills_dir) is False


def test_skill_cli_install_status_update(tmp_path, cli) -> None:
    skills_dir = tmp_path / "skills"
    base = ["--json", "skill"]
    args = ["--dir", str(skills_dir)]

    installed = cli([*base, "install", *args])
    assert installed.exit_code == 0
    payload = json.loads(installed.stdout)
    assert payload["action"] == "installed"
    assert payload["state"] == "up_to_date"

    status = cli([*base, "status", *args])
    assert status.exit_code == 0
    assert json.loads(status.stdout)["installed"] is True

    updated = cli([*base, "update", *args])
    assert updated.exit_code == 0
    assert json.loads(updated.stdout)["action"] == "updated"


def test_skill_cli_refuses_unmanaged_install_without_force(tmp_path, cli) -> None:
    skills_dir = tmp_path / "skills"
    (skills_dir / "bb-sync").mkdir(parents=True)

    result = cli(["skill", "install", "--dir", str(skills_dir)])

    assert result.exit_code == 2
    assert "--force" in result.stderr


def test_skill_cli_update_missing_exits_six(tmp_path, cli) -> None:
    result = cli(["skill", "update", "--dir", str(tmp_path / "skills")])

    assert result.exit_code == 6
    assert "skill install" in result.stderr


def test_non_skill_command_auto_syncs_skill(tmp_path, cli, monkeypatch) -> None:
    from bb_sync.core import skill as skill_module

    calls: list[bool] = []
    monkeypatch.setattr(skill_module, "ensure_skill", lambda: calls.append(True) or True)

    result = cli(["config", "path"])

    assert result.exit_code == 0
    assert calls == [True]


def test_skill_command_does_not_auto_sync(tmp_path, cli, monkeypatch) -> None:
    from bb_sync.core import skill as skill_module

    calls: list[bool] = []
    monkeypatch.setattr(skill_module, "ensure_skill", lambda: calls.append(True) or True)

    result = cli(["skill", "status", "--dir", str(tmp_path / "skills")])

    assert result.exit_code == 0
    assert calls == []
