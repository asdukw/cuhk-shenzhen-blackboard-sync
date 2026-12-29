"""多次同步的课程目录归属。每轮换用新的课程对象，避免沿用内存中的目录名。"""

from pathlib import Path

import pytest

from bb_sync.blackboard.grades_parsing import parse_gradebook
from bb_sync.blackboard.models import Course
from bb_sync.core import service
from conftest import file_snapshot

_TITLE = "CSC5010: Machine Learning"


@pytest.fixture
def catalog(cli, courses, tmp_path, config_file, monkeypatch):
    root = tmp_path / "courses"
    config_file.write_text(f"root: {root.as_posix()}\ninclude: all\n", encoding="utf-8")
    courses[:] = [Course("_1_1", _TITLE)]

    def announcements(page):
        return [
            dict(
                title=f"Assignment {c.bb_id[1]}",
                posted_to=c.title,
                posted_on="December 11, 2026",
                body_markdown=f"Assignment {c.bb_id[1]} due January 14, 2030.",
            )
            for c in courses
        ]

    def grades(page, course, *args, **kwargs):
        return parse_gradebook([{"title": f"Homework {course.bb_id[1]}"}], course=course)

    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", announcements)
    monkeypatch.setattr(service.grades_scraper, "scrape_course_grades", grades)

    def invoke(*args):
        courses[:] = [Course(c.bb_id, c.title) for c in courses]
        result = cli(["--json", *args])
        assert result.exit_code == 0, (result.stderr, result.exception)
        return result.json()

    return root, invoke


def _write_grades(invoke) -> dict[str, Path]:
    result = invoke("grades", "--write")
    assert not result["failed"]
    return {row["course_id"]: Path(row["path"]) for row in result["courses"]}


def test_same_title_new_id_preserves_old_course_and_checked_tasks(catalog, courses):
    root, invoke = catalog
    assert invoke("run")["due_complete"]
    grade = _write_grades(invoke)["_1_1"]
    notice = grade.with_name("announcements.md")
    due = root / "due.md"
    text = due.read_text(encoding="utf-8").replace("- [ ]", "- [x]")
    assert "- [x]" in text and "Assignment 1" in text
    due.write_text(text + "\n手写笔记\n", encoding="utf-8")
    originals = [due, notice, grade]
    before = [file_snapshot(path) for path in originals]
    assert b"Assignment 1" in before[1][0] and b"Homework 1" in before[2][0]

    courses[:] = [Course("_2_1", _TITLE)]
    data = invoke("run")
    assert not data["due_complete"] and data["due_file_status"] == "skipped_scope"
    new_grade = _write_grades(invoke)["_2_1"]
    assert [file_snapshot(path) for path in originals] == before
    assert new_grade != grade and b"Homework 2" in new_grade.read_bytes()
    assert b"Assignment 2" in new_grade.with_name("announcements.md").read_bytes()


@pytest.mark.parametrize(
    ("fixed", "suffix"),
    [(False, " (Term 1)"), (True, " (Term 1)"), (False, " Foundations")],
)
def test_same_id_renamed_after_grades_only_reuses_directory(
    catalog, courses, config_file, fixed, suffix
):
    root, invoke = catalog
    if fixed:
        with config_file.open("a", encoding="utf-8") as f:
            f.write("course_dirs: {CSC5010: ML}\n")
    first = _write_grades(invoke)["_1_1"]
    if fixed:
        assert first.parent == root / "ML"
    title = _TITLE + suffix
    courses[:] = [Course("_1_1", title)]
    [row] = invoke("course", "list")
    assert root / row["folder"] == first.parent
    assert invoke("run")["due_complete"]
    assert title in first.with_name("announcements.md").read_text(encoding="utf-8")
    assert _write_grades(invoke)["_1_1"] == first
    assert title in first.read_text(encoding="utf-8")


def test_later_duplicate_keeps_established_directory(catalog, courses):
    root, invoke = catalog
    first = _write_grades(invoke)["_1_1"]
    courses.insert(0, Course("_2_1", _TITLE + " (Term 2)"))
    both = _write_grades(invoke)
    assert both["_1_1"] == first and both["_2_1"] != first
    assert set(root.glob("*/grades.md")) == set(both.values())
    courses.reverse()
    assert _write_grades(invoke) == both


@pytest.mark.parametrize("case", ["legacy-grades", "broken-grades", "legacy-notice"])
def test_unowned_history_does_not_block_listing_or_get_overwritten(catalog, case):
    root, invoke = catalog
    [initial] = invoke("course", "list")
    folder = root / initial["folder"]
    folder.mkdir(parents=True)
    if case == "legacy-notice":
        old = folder / "announcements.md"
        old.write_text(f"# {_TITLE} — 公告\n\n## 老公告\n", encoding="utf-8")
    else:
        old = folder / "grades.md"
        legacy = f"# CSC5010 成绩\n\n> 更新时间：2025-12-01\n> 数据来自 Blackboard My Grades\n> 课程：{_TITLE}\n"
        old.write_bytes(b"\xff\xfe" if case == "broken-grades" else legacy.encode())
    before = file_snapshot(old)
    [row] = invoke("course", "list")
    assert row["id"] == "_1_1" and list(folder.iterdir()) == [old]
    assert invoke("run")["due_complete"]
    current = _write_grades(invoke)["_1_1"]
    assert file_snapshot(old) == before
    assert current.parent == root / row["folder"] and current.parent != folder
    assert b"Assignment 1" in current.with_name("announcements.md").read_bytes()


@pytest.mark.parametrize("command", ["run", "grades"])
def test_custom_dir_conflict_only_blocks_affected_writes(catalog, courses, config_file, command):
    root, invoke = catalog
    courses.append(Course("_2_1", "CEC5000: Essay"))
    with config_file.open("a", encoding="utf-8") as stream:
        stream.write("course_dirs: {CSC5010: ML}\n")
    folder = root / "ML"
    folder.mkdir(parents=True)
    grade = folder / "grades.md"
    grade.write_text("stale content", encoding="utf-8")
    before = file_snapshot(grade)
    assert len(invoke("course", "list")) == 2
    assert len(invoke("grades")["courses"]) == 2
    if command == "run":
        result = invoke("run")
        assert not result["due_complete"] and not (root / "due.md").exists()
        assert result["courses"] == ["CEC5000"]
        assert (root / "CEC5000_Essay" / "announcements.md").exists()
    else:
        result = invoke("grades", "--write")
        assert result["failed"] == 1
        [other] = result["courses"]
        assert other["course_id"] == "_2_1" and Path(other["path"]).is_file()
    assert file_snapshot(grade) == before
    assert list(folder.iterdir()) == [grade]


def test_dry_run_and_listing_do_not_claim_folder(catalog):
    root, invoke = catalog
    [course] = invoke("course", "list")
    assert not root.exists()
    assert invoke("run", "--dry-run")["due_file_status"] == "dry_run"
    assert not (root / course["folder"]).exists()


def test_renamed_course_uses_marker_without_grades(catalog, courses):
    from bb_sync.blackboard import downloader

    root, invoke = catalog
    assert invoke("run")["due_complete"]
    [initial] = invoke("course", "list")
    folder = root / initial["folder"]
    marker = folder / ".bb-sync-course.json"
    before = file_snapshot(marker)
    assert marker.name not in downloader.build_index(folder)
    courses[:] = [Course("_1_1", "CSC5010: Revised Name")]
    assert invoke("run")["due_complete"]
    [updated] = invoke("course", "list")
    assert initial["folder"] == updated["folder"]
    assert file_snapshot(marker) == before
    assert "Revised Name" in (folder / "announcements.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("bad_marker", ['{"course_id":"_9_1"}', '["malformed"]', "{"])
def test_bad_or_disagreeing_marker_cannot_replace_existing_grades(catalog, bad_marker):
    _, invoke = catalog
    original = _write_grades(invoke)["_1_1"]
    marker = original.parent / ".bb-sync-course.json"
    marker.write_text(bad_marker, encoding="utf-8")
    before = file_snapshot(original), file_snapshot(marker)
    replacement = _write_grades(invoke)["_1_1"]
    assert replacement != original
    assert (file_snapshot(original), file_snapshot(marker)) == before


@pytest.mark.parametrize("name", ["announcements.md", "lectures/notes.pdf"])
def test_legacy_material_or_handwritten_note_remains_unclaimed(catalog, name):
    root, invoke = catalog
    [initial] = invoke("course", "list")
    original = root / initial["folder"]
    notes = original / name
    notes.parent.mkdir(parents=True)
    notes.write_bytes(b"# Notes from a previous term")
    before = file_snapshot(notes)
    assert invoke("run")["due_complete"]
    [row] = invoke("course", "list")
    assert original != root / row["folder"]
    assert not (original / ".bb-sync-course.json").exists()
    assert file_snapshot(notes) == before


def test_custom_directory_retirement_does_not_hide_another_term(catalog, courses, config_file):
    _, invoke = catalog
    with config_file.open("a", encoding="utf-8") as stream:
        stream.write("course_dirs: {CSC5010: ML}\n")
    old = _write_grades(invoke)["_1_1"]
    before = file_snapshot(old)
    courses.append(Course("_2_1", _TITLE + " (Term 2)"))
    courses.append(Course("_3_1", "CEC5000: Essay"))
    with config_file.open("a", encoding="utf-8") as stream:
        stream.write("retired: [ML]\n")
    assert [c["retired"] for c in invoke("course", "list")] == [True, False, False]
    assert [r["course_id"] for r in invoke("due")["due_coverage"]] == ["_2_1", "_3_1"]
    assert [c["course_id"] for c in invoke("grades")["courses"]] == ["_2_1", "_3_1"]
    result = invoke("grades", "--write")
    assert result["failed"] == 1 and result["courses"][0]["course_id"] == "_3_1"
    assert file_snapshot(old) == before


def test_directory_named_after_another_course_id_cannot_hide_its_owner(
    catalog, courses, config_file
):
    _, invoke = catalog
    courses.append(Course("_2_1", "CEC5000: Essay"))
    with config_file.open("a", encoding="utf-8") as stream:
        stream.write('course_dirs: {CSC5010: "_2_1"}\nretired: ["_2_1"]\n')
    assert [c["retired"] for c in invoke("course", "list")] == [False, True]


@pytest.mark.parametrize("command", ["course", "due", "run", "status", "grades"])
def test_retired_course_code_cannot_retire_another_alias(
    catalog, cli, courses, config_file, monkeypatch, command
):
    """目录名恰好是另一课的代码时，明确提示歧义，只按课程本身的标识退役。"""
    courses.append(Course("_2_1", "CEC5000: Essay"))
    with config_file.open("a", encoding="utf-8") as stream:
        stream.write("course_dirs: {CSC5010: CEC5000}\nretired: [CEC5000]\n")
    monkeypatch.setattr(service.status_scraper, "scrape_course_status", lambda *a: [])
    args = ["course", "list"] if command == "course" else [command]
    for extra in ([], ["--course", "CSC5010"]):
        result = cli(["--json", *args, *extra])
        assert result.exit_code == 0, result.stderr
        assert "歧义" in result.stderr and "CEC5000" in result.stderr
        data = result.json()
        if command == "course":
            assert [c["retired"] for c in data] == ([False] if extra else [False, True])
        elif command == "grades":
            assert [c["course_id"] for c in data["courses"]] == ["_1_1"]
        else:
            assert data["courses"] == ["CSC5010"]


@pytest.mark.parametrize("command", ["course", "due", "status", "grades"])
def test_filtering_cannot_make_an_unowned_shared_folder_unique(
    catalog, courses, config_file, monkeypatch, command
):
    _, invoke = catalog
    courses.append(Course("_2_1", "CEC5000: Essay"))
    with config_file.open("a", encoding="utf-8") as stream:
        stream.write("course_dirs: {CSC5010: J1, CEC5000: J1}\nretired: [J1]\n")
    monkeypatch.setattr(service.status_scraper, "scrape_course_status", lambda *a: [])
    args = ["course", "list"] if command == "course" else [command]
    for extra in ([], ["--course", "CSC5010"]):
        data = invoke(*args, *extra)
        expected = ["CSC5010"] if extra else ["CSC5010", "CEC5000"]
        if command == "course":
            assert not any(c["retired"] for c in data)
            assert [c["code"] for c in data] == expected
        elif command == "grades":
            assert [c["course_code"] for c in data["courses"]] == expected
        else:
            assert data["courses"] == expected


@pytest.mark.parametrize("args", [("grades", "--write"), ("run",)])
def test_unowned_shared_folder_rejects_single_course_write(
    catalog, cli, courses, config_file, args
):
    root, _ = catalog
    courses.append(Course("_2_1", "CEC5000: Essay"))
    with config_file.open("a", encoding="utf-8") as stream:
        stream.write("course_dirs: {CSC5010: ML, CEC5000: ML}\n")
    result = cli(["--json", *args, "--course", "CSC5010"])
    assert result.exit_code == 4 and "课程目录冲突" in result.stderr
    assert not (root / "ML").exists()


@pytest.mark.parametrize("shared", [True, False])
def test_first_grade_writes_check_owner_under_directory_lock(catalog, courses, monkeypatch, shared):
    """两个执行者各只看见自己的课，首次写入仍要保护另一课的成绩。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, BrokenBarrierError, local

    from bb_sync.core.errors import NetworkError
    from bb_sync.core.output import Console

    root, _ = catalog
    courses.append(Course("_2_1", "CEC5000: Essay"))
    current = local()
    monkeypatch.setattr(service.scraper, "scrape_courses", lambda *a: [current.course])
    check = service.course_dirs.check_owner
    barrier = Barrier(2)

    def pause_after_check(folder, course):
        check(folder, course)
        # 无锁时两个执行者都会通过首次检查，锁内检查时第二门课要等第一门写完。
        try:
            barrier.wait(timeout=1)
        except BrokenBarrierError:
            if not shared:
                raise

    monkeypatch.setattr(service.course_dirs, "check_owner", pause_after_check)

    def write(course):
        current.course = course
        options = service.GradesOptions(
            root=root,
            console=Console(quiet=True),
            courses=[course.code],
            course_dirs={course.code: "ML" if shared else course.code},
            write=True,
        )
        try:
            [saved] = service.collect_grades(options).courses
        except NetworkError:
            return None
        return saved

    with ThreadPoolExecutor(max_workers=2) as pool:
        written = [entry for entry in pool.map(write, courses) if entry]
    assert len(written) == (1 if shared else 2)
    for entry in written:
        assert entry.course_id in Path(entry.path).read_text(encoding="utf-8")


def test_parent_course_attachment_cannot_take_nested_marker(
    catalog, cli, courses, config_file, monkeypatch
):
    """父课附件恰好与子课标记同名同内容，单课执行同样拒绝嵌套目录。"""
    from contextlib import nullcontext

    from bb_sync.blackboard.models import ContentScan
    from test_downloader import _FakeAPIResponse, _FakePage, _FakeRequestContext, _file_item

    root, _ = catalog
    courses.append(Course("_2_1", "CEC5000: Essay"))
    with config_file.open("a", encoding="utf-8") as stream:
        stream.write("course_dirs: {CSC5010: ML, CEC5000: ML/lectures}\n")
    parent = root / "ML"
    child = parent / "lectures"
    service.course_dirs.claim(parent, courses[0])
    service.course_dirs.claim(child, courses[1])
    marker = child / ".bb-sync-course.json"
    before = file_snapshot(marker)
    item = _file_item(marker.name)
    monkeypatch.setattr(
        service.content, "scan_content_tree", lambda *a, **kw: ContentScan(files=[item], pages=1)
    )
    page = _FakePage(error=RuntimeError("使用离线 GET"))
    monkeypatch.setattr(service.launcher, "open_page", lambda *a, **kw: nullcontext(page))
    results = []
    for n, body in enumerate((before[0], before[0].replace(b"_2_1", b"_3_1"))):
        response = _FakeAPIResponse(
            body=body, headers={"content-length": str(len(body)), "etag": f'"v{n}"'}
        )
        request = _FakeRequestContext(head=response, get=response)
        monkeypatch.setattr(page, "request", request, raising=False)
        results.append(cli(["--json", "run", "--course", "CSC5010"]))
    assert file_snapshot(marker) == before
    assert all(r.exit_code == 4 and "课程目录冲突" in r.stderr for r in results)
    assert not (parent / "announcements.md").exists()


def test_grade_folder_claimed_during_read_only_blocks_one_course(catalog, courses, monkeypatch):
    root, invoke = catalog
    courses.append(Course("_2_1", "CEC5000: Essay"))
    first = root / invoke("course", "list")[0]["folder"]
    marker = first / ".bb-sync-course.json"
    original = service.grades_scraper.scrape_course_grades

    def grades(page, course, *args, **kwargs):
        if course.bb_id == "_1_1":
            first.mkdir()
            marker.write_text('{"course_id":"_9_1"}', encoding="utf-8")
        return original(page, course, *args, **kwargs)

    monkeypatch.setattr(service.grades_scraper, "scrape_course_grades", grades)
    result = invoke("grades", "--write")
    assert result["failed"] == 1 and result["courses"][0]["course_id"] == "_2_1"
    assert marker.read_text(encoding="utf-8") == '{"course_id":"_9_1"}'
    assert not (first / "grades.md").exists()
