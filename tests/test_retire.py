"""课程退役配置、活跃度追踪、双重判定与 CLI 命令的离线单元测试。"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

from bb_sync import paths
from bb_sync.blackboard.models import Course, DueItem, FileItem, StaleCourse, SyncStats
from bb_sync.core import activity, config_store, service
from bb_sync.core.config import DEFAULT_CONFIG_TEXT, Settings, load_settings
from bb_sync.core.errors import ConfigError, NotFoundError, UsageError
from bb_sync.core.output import Console

# ---------------------------------------------------------------- Settings 配置与环境变量


def test_settings_retired_and_stale_days_defaults() -> None:
    settings = Settings()
    assert settings.retired == []
    assert settings.stale_days == 30


def test_settings_retired_normalizes_scalar_and_empty() -> None:
    assert Settings.model_validate({"retired": None}).retired == []
    assert Settings.model_validate({"retired": ""}).retired == []
    assert Settings.model_validate({"retired": "  CSC1001  "}).retired == ["CSC1001"]
    assert Settings.model_validate({"retired": [" CSC1001 ", "", "MAT1001"]}).retired == [
        "CSC1001",
        "MAT1001",
    ]


def test_settings_stale_days_allows_zero_and_rejects_negative_or_bool(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"

    cfg.write_text("stale_days: 0\n", encoding="utf-8")
    settings, _ = load_settings(cfg)
    assert settings.stale_days == 0

    cfg.write_text("stale_days: -1\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_neg:
        load_settings(cfg)
    assert "stale_days" in exc_neg.value.hint

    cfg.write_text("stale_days: true\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_bool:
        load_settings(cfg)
    assert "stale_days" in exc_bool.value.hint


@pytest.mark.parametrize(
    ("raw_env", "expected"),
    [
        ("[CSC1001, MAT1001]", ["CSC1001", "MAT1001"]),
        ("CSC1001", ["CSC1001"]),
        ("[]", []),
        ("", []),
    ],
)
def test_env_override_retired_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_env: str, expected: list[str]
) -> None:
    monkeypatch.setenv("BB_SYNC_RETIRED", raw_env)
    settings, _ = load_settings(tmp_path / "missing.yaml")
    assert settings.retired == expected


def test_env_override_stale_days(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BB_SYNC_STALE_DAYS", "0")
    settings, _ = load_settings(tmp_path / "missing.yaml")
    assert settings.stale_days == 0

    monkeypatch.setenv("BB_SYNC_STALE_DAYS", "45")
    settings, _ = load_settings(tmp_path / "missing.yaml")
    assert settings.stale_days == 45

    monkeypatch.setenv("BB_SYNC_STALE_DAYS", "-5")
    with pytest.raises(ConfigError) as excinfo:
        load_settings(tmp_path / "missing.yaml")
    assert "stale_days" in excinfo.value.hint


def test_default_config_and_example_include_retire_keys() -> None:
    default_data = yaml.safe_load(DEFAULT_CONFIG_TEXT)
    assert default_data["retired"] == []
    assert default_data["stale_days"] == 30
    validated_default = Settings.model_validate(default_data)
    assert validated_default.retired == []
    assert validated_default.stale_days == 30

    repo_root = Path(__file__).resolve().parents[1]
    example_data = yaml.safe_load((repo_root / "config.example.yaml").read_text(encoding="utf-8"))
    assert example_data["retired"] == []
    assert example_data["stale_days"] == 30
    Settings.model_validate(example_data)


def test_config_store_edits_block_and_flow_lists_cleanly(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "# 顶部注释\nretired:\n  - CSC1001\n  - MAT1001\n# 下个键注释\nstale_days: 30\n",
        encoding="utf-8",
    )
    config_store.apply_to_file(
        cfg, "retired", config_store.format_yaml_list(["CSC1001", "Fall Seminar"])
    )
    text = cfg.read_text(encoding="utf-8")
    assert "# 顶部注释" in text
    assert "# 下个键注释" in text
    parsed = yaml.safe_load(text)
    assert parsed["retired"] == ["CSC1001", "Fall Seminar"]
    assert parsed["stale_days"] == 30

    # unset 列表键应删除该键以恢复默认，不能改成 {}
    config_store.apply_to_file(cfg, "retired", None)
    parsed_after = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert "retired" not in parsed_after
    assert parsed_after["stale_days"] == 30


# ---------------------------------------------------------------- 活跃度读写与基线策略


def test_activity_store_atomic_roundtrip_and_corrupt_recovery(isolated_env: Path) -> None:
    target = paths.activity_file()
    assert target == isolated_env / ".bb-sync" / "course_activity.json"
    assert activity.load_activity_store() == {}

    record = activity.CourseActivityRecord(
        course_id="_100_1",
        code="CSC1001",
        title="CSC1001: Intro to CS",
        first_seen_at="2026-09-01",
        last_activity_at="2026-09-10",
        last_seen_at="2026-10-20",
        announcement_digest="abc123",
        due_digest="def456",
    )
    saved_path = activity.save_activity_store({"_100_1": record})
    assert saved_path == target
    assert target.exists()
    # 原子替换后目录中不应残留 .tmp 文件
    assert not list(target.parent.glob("*.tmp"))

    loaded = activity.load_activity_store()
    assert loaded == {"_100_1": record}

    # 状态文件损坏时容错返回空表，不中断同步
    target.write_text("{broken json", encoding="utf-8")
    assert activity.load_activity_store() == {}


def test_first_sync_baseline_prevents_false_positives() -> None:
    today = date(2026, 10, 20)
    course = Course(bb_id="_1_1", title="CSC1001: Intro to CS")
    old_ann = [{"title": "Welcome", "posted_on": "Posted on: Monday, September 1, 2026 9:00 AM"}]

    # 1) 首次见到且无历史日期信号 -> 初始化为 today，不误报
    rec_no_signal = activity.update_course_activity(
        None,
        activity.CourseActivitySignal(course=course, downloaded=0, announcements=[]),
        today=today,
    )
    assert rec_no_signal.last_activity_at == "2026-10-20"

    # 2) 首次见到且公告抓取失败 -> 初始化为 today，不误报
    rec_ann_failed = activity.update_course_activity(
        None,
        activity.CourseActivitySignal(course=course, downloaded=0, announcements=None),
        today=today,
    )
    assert rec_ann_failed.last_activity_at == "2026-10-20"

    # 3) 首次见到且本轮有新下载（即便公告是很久以前）-> 活跃日为 today，不误报
    rec_downloaded = activity.update_course_activity(
        None,
        activity.CourseActivitySignal(course=course, downloaded=2, announcements=old_ann),
        today=today,
    )
    assert rec_downloaded.last_activity_at == "2026-10-20"

    # 4) 首次见到、无新下载、公告已 49 天前，但本地课件 3 天前刚更新 -> 取最近时间，不误报
    rec_local_fresh = activity.update_course_activity(
        None,
        activity.CourseActivitySignal(
            course=course,
            downloaded=0,
            announcements=old_ann,
            local_material_date=date(2026, 10, 17),
        ),
        today=today,
    )
    assert rec_local_fresh.last_activity_at == "2026-10-17"

    # 5) 首次见到、无新下载、无近期本地课件，仅有 49 天前的历史公告 -> 采信历史日期基线
    rec_truly_old = activity.update_course_activity(
        None,
        activity.CourseActivitySignal(course=course, downloaded=0, announcements=old_ann),
        today=today,
    )
    assert rec_truly_old.last_activity_at == "2026-09-01"


def test_subsequent_sync_advances_activity_on_signals_and_preserves_other_courses() -> None:
    course_a = Course(bb_id="_1_1", title="CSC1001: Intro")
    course_b = Course(bb_id="_2_1", title="MAT1001: Calculus")
    day1 = date(2026, 9, 1)
    day2 = date(2026, 10, 15)

    ann_v1 = [{"title": "Init", "posted_on": "Posted on: September 1, 2026", "body_markdown": "hi"}]
    ann_v2 = [
        *ann_v1,
        {"title": "Update", "posted_on": "Posted on: October 15, 2026", "body_markdown": "new"},
    ]
    due_v1 = [DueItem("_1_1", "CSC1001", course_a.title, "HW1", date(2026, 9, 10))]
    due_v2 = [*due_v1, DueItem("_1_1", "CSC1001", course_a.title, "HW2", date(2026, 10, 25))]

    store, _ = activity.evaluate_courses(
        {},
        [
            activity.CourseActivitySignal(course=course_a, announcements=ann_v1, due_items=due_v1),
            activity.CourseActivitySignal(course=course_b, announcements=ann_v1),
        ],
        stale_days=30,
        today=day1,
    )
    assert store["_1_1"].last_activity_at == "2026-09-01"
    assert store["_2_1"].last_activity_at == "2026-09-01"

    # 仅同步 course_a 且公告变化 -> course_a 推进到 day2，未同步的 course_b 原样保留
    store_ann, stale_ann = activity.evaluate_courses(
        store,
        [activity.CourseActivitySignal(course=course_a, announcements=ann_v2, due_items=due_v1)],
        stale_days=30,
        today=day2,
    )
    assert store_ann["_1_1"].last_activity_at == "2026-10-15"
    assert store_ann["_2_1"].last_activity_at == "2026-09-01"
    assert stale_ann == []

    # 待办条目变化 -> 推进到 day2
    store_due, _ = activity.evaluate_courses(
        store,
        [activity.CourseActivitySignal(course=course_a, announcements=ann_v1, due_items=due_v2)],
        stale_days=30,
        today=day2,
    )
    assert store_due["_1_1"].last_activity_at == "2026-10-15"

    # 新下载附件 -> 推进到 day2
    store_dl, _ = activity.evaluate_courses(
        store,
        [
            activity.CourseActivitySignal(
                course=course_a, downloaded=1, announcements=ann_v1, due_items=due_v1
            )
        ],
        stale_days=30,
        today=day2,
    )
    assert store_dl["_1_1"].last_activity_at == "2026-10-15"


# ---------------------------------------------------------------- 双重判定逻辑


def test_dual_condition_stale_detection_boundaries() -> None:
    today = date(2026, 10, 31)
    c_exact = Course(bb_id="_1_1", title="CSC1001: Exact 30 Days")
    c_old = Course(bb_id="_2_1", title="MAT1001: Very Old")
    c_future_due = Course(bb_id="_3_1", title="ENG1001: Has Future Due")
    c_today_due = Course(bb_id="_4_1", title="PHY1001: Due Today")
    c_fresh = Course(bb_id="_5_1", title="BIO1001: 29 Days")
    c_retired = Course(bb_id="_6_1", title="HIS1001: Already Retired")
    c_excluded = Course(bb_id="_7_1", title="ART1001: Excluded")
    c_incomplete = Course(bb_id="_8_1", title="ECO1001: Due Scan Failed")

    def _rec(course: Course, last_date: str) -> activity.CourseActivityRecord:
        return activity.CourseActivityRecord(
            course_id=course.bb_id,
            code=course.code,
            title=course.title,
            first_seen_at=last_date,
            last_activity_at=last_date,
            last_seen_at=last_date,
            announcement_digest="same",
            due_digest="same",
        )

    store = {
        c_exact.bb_id: _rec(c_exact, "2026-10-01"),  # 恰好 30 天
        c_old.bb_id: _rec(c_old, "2026-09-19"),  # 42 天
        c_future_due.bb_id: _rec(c_future_due, "2026-09-01"),  # 60 天，但有未来 deadline
        c_today_due.bb_id: _rec(c_today_due, "2026-09-01"),  # 60 天，但今天截止
        c_fresh.bb_id: _rec(c_fresh, "2026-10-02"),  # 29 天 < 30
        c_retired.bb_id: _rec(c_retired, "2026-08-01"),  # 已退役，不重复提醒
        c_excluded.bb_id: _rec(c_excluded, "2026-08-01"),  # 已排除，不提醒
        c_incomplete.bb_id: _rec(c_incomplete, "2026-08-01"),  # 待办抓取失败，保守跳过
    }
    signals = [
        activity.CourseActivitySignal(
            course=c_exact,
            announcements=[],
            due_items=[DueItem("_1_1", "CSC1001", c_exact.title, "Old HW", date(2026, 9, 20))],
        ),
        activity.CourseActivitySignal(course=c_old, announcements=[], due_items=[]),
        activity.CourseActivitySignal(
            course=c_future_due,
            announcements=[],
            due_items=[
                DueItem("_3_1", "ENG1001", c_future_due.title, "Final", date(2026, 11, 5), "exam")
            ],
        ),
        activity.CourseActivitySignal(
            course=c_today_due,
            announcements=[],
            due_items=[DueItem("_4_1", "PHY1001", c_today_due.title, "HW3", date(2026, 10, 31))],
        ),
        activity.CourseActivitySignal(course=c_fresh, announcements=[], due_items=[]),
        activity.CourseActivitySignal(course=c_retired, announcements=[], due_items=[]),
        activity.CourseActivitySignal(course=c_excluded, announcements=[], due_items=[]),
        activity.CourseActivitySignal(
            course=c_incomplete, announcements=[], due_items=[], due_complete=False
        ),
    ]
    # 确保上面用于测试旧记录的 digest 与空列表一致，避免误把空变化当成活跃更新
    empty_ann_digest = activity._announcements_digest([])
    empty_due_digest = activity._due_digest([])
    for key, rec in list(store.items()):
        store[key] = activity.CourseActivityRecord(
            course_id=rec.course_id,
            code=rec.code,
            title=rec.title,
            first_seen_at=rec.first_seen_at,
            last_activity_at=rec.last_activity_at,
            last_seen_at=rec.last_seen_at,
            announcement_digest=empty_ann_digest,
            due_digest=(
                activity._due_digest(signals[0].due_items) if key == "_1_1" else empty_due_digest
            ),
        )

    _, stale = activity.evaluate_courses(
        store,
        signals,
        stale_days=30,
        retired=["HIS1001"],
        excluded=["ART1001"],
        today=today,
    )
    assert [(item.course, item.inactive_days) for item in stale] == [
        ("MAT1001", 42),
        ("CSC1001", 30),
    ]

    # stale_days=0 关闭提醒
    _, disabled = activity.evaluate_courses(
        store,
        signals,
        stale_days=0,
        retired=["HIS1001"],
        excluded=["ART1001"],
        today=today,
    )
    assert disabled == []


# ---------------------------------------------------------------- 课程过滤与 --include-retired


def test_course_matching_and_filter_retired_courses() -> None:
    c1 = Course(bb_id="_1_1", title="CSC1001: Intro to CS", slug="CSC1001_Intro")
    c2 = Course(bb_id="_2_1", title="Fall Reading Seminar", slug="Fall_Reading_Seminar")
    c3 = Course(bb_id="_3_1", title="CSC1002: Data Structures", slug="CSC1002_DS")

    assert activity.matches_course(c1, "csc1001") is True
    assert activity.matches_course(c1, "CSC100") is False  # 不做松散子串误匹配
    assert activity.matches_course(c2, "fall reading seminar") is True
    assert activity.matches_course(c3, "_3_1") is True

    active, skipped = activity.filter_retired_courses(
        [c1, c2, c3], ["csc1001", "Fall Reading Seminar"]
    )
    assert [c.bb_id for c in active] == ["_3_1"]
    assert [c.bb_id for c in skipped] == ["_1_1", "_2_1"]


class _FakePage:
    request = object()


def _patch_fake_sync_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    courses: list[Course],
    *,
    announcements: dict[str, list[dict[str, str]]] | None = None,
    due_items: list[DueItem] | None = None,
    files_by_course: dict[str, list[FileItem]] | None = None,
    download_status: str = "exists",
) -> list[str]:
    """把 run_sync / run_due / collect_status 的浏览器与站点层替换为离线替身。"""
    synced_courses: list[str] = []

    monkeypatch.setattr(
        service.launcher,
        "open_page",
        lambda *args, **kwargs: contextlib.nullcontext(_FakePage()),
    )
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(service.scraper, "scrape_courses", lambda page, include, console: courses)
    monkeypatch.setattr(
        service,
        "_load_announcements",
        lambda page, active, console: (
            {c.bb_id: [] for c in active} if announcements is None else announcements
        ),
    )

    def _fake_menu(_page, course: Course):
        synced_courses.append(course.code or course.title)
        return [("https://bb/area", "Lectures")]

    monkeypatch.setattr(service.scraper, "collect_menu_links", _fake_menu)
    monkeypatch.setattr(
        service.scraper,
        "find_files",
        lambda page, area_url, area_name, *args, **kwargs: (files_by_course or {}).get(
            synced_courses[-1], []
        ),
    )

    class _FakeDownloadSession:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def download_item(self, item: FileItem, course_dir: Path, dry_run: bool, index):
            if dry_run:
                return ("would-download", item.name or "file.pdf")
            return (download_status, item.name or "file.pdf")

    monkeypatch.setattr(service.downloader, "DownloadSession", _FakeDownloadSession)
    monkeypatch.setattr(
        service.scraper,
        "scrape_due_items",
        lambda page, course, console: [
            item for item in (due_items or []) if item.course_id == course.bb_id
        ],
    )
    monkeypatch.setattr(service.scraper, "parse_announcement_due_items", lambda entries, course: [])
    monkeypatch.setattr(
        service.status_scraper,
        "scrape_course_status",
        lambda page, course, console: [],
    )
    return synced_courses


def test_run_sync_skips_retired_and_supports_include_retired(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c_old = Course(bb_id="_1_1", title="CSC1001: Old Course")
    c_now = Course(bb_id="_2_1", title="CSC5010: Active Course")
    root = isolated_env / "courses"

    # 默认跳过已退役的 CSC1001
    synced_default = _patch_fake_sync_pipeline(monkeypatch, [c_old, c_now])
    settings = Settings(root=str(root), retired=["CSC1001"], stale_days=30)
    stats_default = service.run_sync(
        service.SyncOptions(
            settings=settings,
            config_path=isolated_env / "config.yaml",
            root=root,
            console=Console(quiet=True),
        )
    )
    assert stats_default.courses == ["CSC5010"]
    assert synced_default == ["CSC5010"]

    # --include-retired 临时包含已退役课程，且不修改 retired 配置
    synced_all = _patch_fake_sync_pipeline(monkeypatch, [c_old, c_now])
    stats_all = service.run_sync(
        service.SyncOptions(
            settings=settings,
            config_path=isolated_env / "config.yaml",
            root=root,
            console=Console(quiet=True),
            include_retired=True,
        )
    )
    assert stats_all.courses == ["CSC1001", "CSC5010"]
    assert synced_all == ["CSC1001", "CSC5010"]
    assert settings.retired == ["CSC1001"]


def test_run_due_and_status_respect_retired_and_raise_when_all_retired(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c_old = Course(bb_id="_1_1", title="CSC1001: Old Course")
    c_now = Course(bb_id="_2_1", title="CSC5010: Active Course")
    root = isolated_env / "courses"
    _patch_fake_sync_pipeline(monkeypatch, [c_old, c_now])

    settings = Settings(root=str(root), retired=["CSC1001"])
    due_stats = service.run_due(
        service.DueOptions(settings=settings, root=root, console=Console(quiet=True))
    )
    assert due_stats.courses == ["CSC5010"]

    due_with_retired = service.run_due(
        service.DueOptions(
            settings=settings, root=root, console=Console(quiet=True), include_retired=True
        )
    )
    assert due_with_retired.courses == ["CSC1001", "CSC5010"]

    status_default = service.collect_status(
        service.StatusOptions(console=Console(quiet=True), retired=["CSC1001"])
    )
    assert status_default.courses == ["CSC5010"]

    status_all = service.collect_status(
        service.StatusOptions(
            console=Console(quiet=True), retired=["CSC1001"], include_retired=True
        )
    )
    assert status_all.courses == ["CSC1001", "CSC5010"]

    # 所有匹配课程都已退役时给出带 hint 的 NotFoundError
    _patch_fake_sync_pipeline(monkeypatch, [c_old])
    with pytest.raises(NotFoundError) as excinfo:
        service.run_due(
            service.DueOptions(settings=settings, root=root, console=Console(quiet=True))
        )
    assert "--include-retired" in excinfo.value.hint
    assert "course unretire" in excinfo.value.hint


def test_run_sync_dry_run_does_not_write_activity_file(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c_now = Course(bb_id="_2_1", title="CSC5010: Active Course")
    root = isolated_env / "courses"
    _patch_fake_sync_pipeline(monkeypatch, [c_now])

    settings = Settings(root=str(root), stale_days=30)
    service.run_sync(
        service.SyncOptions(
            settings=settings,
            config_path=isolated_env / "config.yaml",
            root=root,
            console=Console(quiet=True),
            dry_run=True,
        )
    )
    assert not paths.activity_file().exists()

    # 已有文件时 --dry-run 也不修改原内容
    original_record = activity.CourseActivityRecord(
        course_id="_2_1",
        code="CSC5010",
        title=c_now.title,
        first_seen_at="2026-08-01",
        last_activity_at="2026-08-01",
        last_seen_at="2026-08-01",
    )
    activity.save_activity_store({"_2_1": original_record})
    before = paths.activity_file().read_text(encoding="utf-8")

    service.run_sync(
        service.SyncOptions(
            settings=settings,
            config_path=isolated_env / "config.yaml",
            root=root,
            console=Console(quiet=True),
            dry_run=True,
        )
    )
    assert paths.activity_file().read_text(encoding="utf-8") == before


# ---------------------------------------------------------------- run 提醒输出（文本 / --quiet / --json）


def test_run_stale_reminder_text_quiet_and_json(
    cli, config_file: Path, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = isolated_env / "courses"
    config_file.write_text(f"root: {root}\nstale_days: 30\nretired: []\n", encoding="utf-8")
    c_old = Course(bb_id="_1_1", title="CSC1001: Intro to CS")
    _patch_fake_sync_pipeline(
        monkeypatch,
        [c_old],
        announcements={
            "_1_1": [
                {"title": "Old Notice", "posted_on": "Posted on: July 1, 2026", "body_markdown": ""}
            ]
        },
        due_items=[],
    )

    # 1) 文本模式：stderr 输出低打扰退役提示，stdout 为空
    text_res = cli(["run"])
    assert text_res.exit_code == 0
    assert text_res.stdout == ""
    assert "提示：以下课程已超过 30 天无更新且无未到期任务：" in text_res.stderr
    assert "CSC1001" in text_res.stderr
    assert "bb-sync course retire CSC1001" in text_res.stderr
    assert paths.activity_file().exists()

    # 2) --quiet 模式：退役提示静默
    quiet_res = cli(["--quiet", "run"])
    assert quiet_res.exit_code == 0
    assert quiet_res.stdout == ""
    assert "bb-sync course retire" not in quiet_res.stderr

    # 3) --json 模式：stdout 仅单个合法 JSON 文档，包含结构化 stale_courses
    json_res = cli(["--json", "run"])
    assert json_res.exit_code == 0
    payload = json.loads(json_res.stdout)
    assert len(payload["stale_courses"]) == 1
    stale = payload["stale_courses"][0]
    assert stale["course"] == "CSC1001"
    assert stale["course_id"] == "_1_1"
    assert stale["last_activity_at"] == "2026-07-01"
    assert stale["inactive_days"] >= 30


def test_cli_include_retired_flag_forwarded_to_services(
    cli, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file.write_text("root: ~/courses\nretired: [CSC1001]\n", encoding="utf-8")
    seen: dict[str, bool] = {}

    def _fake_run(options: service.SyncOptions) -> SyncStats:
        seen["run"] = options.include_retired
        return SyncStats(
            stale_courses=[
                StaleCourse("CSC1001", "_1_1", "CSC1001: Old", 42, "2026-09-01"),
            ]
        )

    def _fake_due(options: service.DueOptions):
        from bb_sync.blackboard.models import DueStats

        seen["due"] = options.include_retired
        return DueStats(path=str(options.root / "due.md"))

    def _fake_status(options: service.StatusOptions):
        from bb_sync.blackboard.models import StatusStats

        seen["status"] = options.include_retired
        return StatusStats()

    monkeypatch.setattr(service, "run_sync", _fake_run)
    monkeypatch.setattr(service, "run_due", _fake_due)
    monkeypatch.setattr(service, "collect_status", _fake_status)

    assert cli(["--json", "run", "--include-retired"]).exit_code == 0
    assert cli(["--json", "due", "--include-retired"]).exit_code == 0
    assert cli(["--json", "status", "--include-retired"]).exit_code == 0
    assert seen == {"run": True, "due": True, "status": True}


# ---------------------------------------------------------------- CLI course retire / unretire / list


def test_course_retire_and_unretire_persist_config_and_json_contract(
    cli, config_file: Path
) -> None:
    config_file.write_text(
        "# 保留这条注释\nroot: ~/courses\ninclude: all\nretired: []\nunknown_key: keep-me\n",
        encoding="utf-8",
    )

    # 批量退役 + 大小写归一 + 幂等去重
    res1 = cli(["--json", "course", "retire", "csc1001", "MAT1001", "CSC1001", "Fall Seminar"])
    assert res1.exit_code == 0
    payload1 = json.loads(res1.stdout)
    assert payload1 == {
        "action": "retire",
        "path": str(config_file),
        "added": ["CSC1001", "MAT1001", "Fall Seminar"],
        "already_retired": [],
        "retired": ["CSC1001", "MAT1001", "Fall Seminar"],
    }

    content = config_file.read_text(encoding="utf-8")
    assert "# 保留这条注释" in content
    assert "unknown_key: keep-me" in content
    assert yaml.safe_load(content)["retired"] == ["CSC1001", "MAT1001", "Fall Seminar"]

    # 再次退役已存在项：幂等，不重复写入
    res2 = cli(["--json", "course", "retire", "csc1001", "ENG1001"])
    assert res2.exit_code == 0
    payload2 = json.loads(res2.stdout)
    assert payload2["added"] == ["ENG1001"]
    assert payload2["already_retired"] == ["CSC1001"]
    assert payload2["retired"] == ["CSC1001", "MAT1001", "Fall Seminar", "ENG1001"]

    # 恢复部分课程 + 提示未在列表中的项
    res3 = cli(["--json", "course", "unretire", "mat1001", "NOT_IN_LIST"])
    assert res3.exit_code == 0
    payload3 = json.loads(res3.stdout)
    assert payload3 == {
        "action": "unretire",
        "path": str(config_file),
        "removed": ["MAT1001"],
        "not_found": ["NOT_IN_LIST"],
        "retired": ["CSC1001", "Fall Seminar", "ENG1001"],
    }
    assert yaml.safe_load(config_file.read_text(encoding="utf-8"))["retired"] == [
        "CSC1001",
        "Fall Seminar",
        "ENG1001",
    ]


def test_course_retire_and_unretire_missing_args_raise_usage_error(cli) -> None:
    res_retire = cli(["course", "retire"])
    assert res_retire.exit_code == 2
    assert isinstance(res_retire.exception, UsageError)
    assert res_retire.stdout == ""
    assert "bb-sync course retire" in res_retire.stderr

    res_unretire = cli(["course", "unretire"])
    assert res_unretire.exit_code == 2
    assert isinstance(res_unretire.exception, UsageError)
    assert res_unretire.stdout == ""
    assert "bb-sync course unretire" in res_unretire.stderr


def test_course_unretire_missing_default_and_explicit_config(
    cli, config_file: Path, tmp_path: Path
) -> None:
    # 默认配置尚未创建时，unretire 幂等返回 not_found，不报错
    res = cli(["--json", "course", "unretire", "CSC1001"])
    assert res.exit_code == 0
    assert not config_file.exists()
    payload = json.loads(res.stdout)
    assert payload["removed"] == []
    assert payload["not_found"] == ["CSC1001"]

    # 显式 --config 指向不存在文件时返回 ConfigError（退出码 4）
    missing = tmp_path / "missing.yaml"
    res_missing = cli(["--config", str(missing), "course", "retire", "CSC1001"])
    assert res_missing.exit_code == 4


def test_course_list_marks_retired_in_table_and_json(
    cli, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file.write_text("retired: [CSC1001]\n", encoding="utf-8")
    courses = [
        Course(bb_id="_1_1", title="CSC1001: Old Course", slug="CSC1001_Old"),
        Course(bb_id="_2_1", title="CSC5010: Active Course", slug="CSC5010_Active"),
    ]
    monkeypatch.setattr(service, "list_courses", lambda _options: courses)

    table_res = cli(["course", "list"])
    assert table_res.exit_code == 0
    assert "[retired]" in table_res.stdout
    assert "CSC1001" in table_res.stdout
    assert "CSC5010" in table_res.stdout

    json_res = cli(["--json", "course", "list"])
    assert json_res.exit_code == 0
    payload = json.loads(json_res.stdout)
    assert payload == [
        {
            "id": "_1_1",
            "code": "CSC1001",
            "title": "CSC1001: Old Course",
            "folder": "CSC1001_Old",
            "retired": True,
        },
        {
            "id": "_2_1",
            "code": "CSC5010",
            "title": "CSC5010: Active Course",
            "folder": "CSC5010_Active",
            "retired": False,
        },
    ]


def test_course_help_exposes_subcommands_and_multiline_examples(cli) -> None:
    result = cli(["course", "--help"])
    assert result.exit_code == 0
    for word in ("list", "retire", "unretire", "示例：", "bb-sync course retire CSC1001"):
        assert word in result.stdout


# ---------------------------------------------------------------- 冷启动防线


def test_activity_and_course_retire_do_not_import_playwright(tmp_path: Path) -> None:
    """新模块与离线 course retire 命令不得导入 Playwright。"""
    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import contextlib, io, sys\n"
        "import bb_sync.core.activity\n"
        "import bb_sync.commands.course\n"
        "from bb_sync.cli import main\n"
        "sys.argv = ['bb-sync', '--json', 'course', 'retire', 'CSC1001']\n"
        "buf = io.StringIO()\n"
        "with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):\n"
        "    try:\n"
        "        main()\n"
        "    except SystemExit as exc:\n"
        "        if exc.code not in (0, None):\n"
        "            raise\n"
        "print('playwright' in {m.split('.')[0] for m in sys.modules})\n"
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src) + (os.pathsep + existing if existing else "")
    env["BB_SYNC_HOME"] = str(tmp_path / ".bb-sync")
    env["BB_SYNC_NO_UPDATE_CHECK"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"
