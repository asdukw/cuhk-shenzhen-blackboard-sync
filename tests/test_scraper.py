"""Blackboard 课程与内容区抓取辅助函数与等待策略的单元测试。"""

from __future__ import annotations

import pytest

# ---------------------------------------------------------------- 抓取辅助函数


def test_match_category_priority() -> None:
    from bb_sync.blackboard.scraper import match_category
    from bb_sync.core.config import DEFAULT_KEYWORDS

    # assignments 优先于 tutorials
    assert match_category("Homework and lab notes", DEFAULT_KEYWORDS) == "assignments"
    assert match_category("Tutorial slides", DEFAULT_KEYWORDS) == "tutorials"
    assert match_category("Lecture 01", DEFAULT_KEYWORDS) == "lectures"
    assert match_category("misc", DEFAULT_KEYWORDS) is None


def test_categorize_falls_back_to_lectures() -> None:
    from bb_sync.blackboard.scraper import categorize
    from bb_sync.core.config import DEFAULT_KEYWORDS

    assert categorize("随便什么", DEFAULT_KEYWORDS) == "lectures"


def test_match_category_is_case_insensitive() -> None:
    from bb_sync.blackboard.scraper import match_category
    from bb_sync.core.config import DEFAULT_KEYWORDS

    assert match_category("HOMEWORK 1", DEFAULT_KEYWORDS) == "assignments"


def test_match_category_does_not_hit_inside_words() -> None:
    """短关键词按整词匹配：Syllabus 不能被 lab 命中而进 tutorials。"""
    from bb_sync.blackboard.scraper import match_category
    from bb_sync.core.config import DEFAULT_KEYWORDS

    assert match_category("Syllabus.pdf", DEFAULT_KEYWORDS) is None
    assert match_category("Collaborative notes", DEFAULT_KEYWORDS) == "lectures"
    assert match_category("Assessment Scheme", DEFAULT_KEYWORDS) == "assignments"
    assert match_category("Lab 1", DEFAULT_KEYWORDS) == "tutorials"
    assert match_category("Labs", DEFAULT_KEYWORDS) == "tutorials"
    assert match_category("hw1.pdf", DEFAULT_KEYWORDS) == "assignments"
    assert match_category("Assignments", DEFAULT_KEYWORDS) == "assignments"
    # 连写的 CamelCase 词仍要识别（PropLogicHomeWork2026 是 HW5 题目）
    assert match_category("PropLogicHomeWork2026.pdf", DEFAULT_KEYWORDS) == "assignments"
    assert match_category("Content / Group Project", DEFAULT_KEYWORDS) == "assignments"


class _FakeFolderPage:
    """只实现 find_files 会用到的 goto / 等待 / 选择器接口。"""

    def __init__(self, pages: dict[str, dict[str, list]]) -> None:
        self.pages = pages
        self.url = ""

    def goto(self, url: str, **kwargs):
        self.url = url

        class _Resp:
            status = 200

        return _Resp()

    def wait_for_selector(self, *args, **kwargs) -> None:
        return None

    def wait_for_load_state(self, *args, **kwargs) -> None:
        return None

    def wait_for_timeout(self, *args, **kwargs) -> None:
        return None

    def eval_on_selector_all(self, selector: str, script: str = ""):
        data = self.pages.get(self.url, {})
        if "bbcswebdav" in selector:
            return data.get("files", [])
        if "listContent.jsp" in selector:
            return data.get("folders", [])
        return []


def _content_link(cid: str, name: str) -> list[str]:
    return [
        f"https://bb.cuhk.edu.cn/webapps/blackboard/content/listContent.jsp?content_id={cid}&mode=reset",
        name,
    ]


def test_find_files_skips_menu_links_and_keeps_ancestor_folder_semantics() -> None:
    """顶层菜单链接不能被当成子文件夹提前消费，内容区父路径要参与归类。"""
    from bb_sync.blackboard.scraper import find_files
    from bb_sync.core.config import DEFAULT_KEYWORDS

    url_a = "https://bb/a"
    url_b = "https://bb/b"
    url_c = _content_link("_3_1", "Assignments")[0]
    url_d = _content_link("_4_1", "Week 1")[0]
    menu_ids = {"_1_1", "_2_1"}
    pages = {
        url_a: {
            "files": [["https://bb/f/syllabus", "Syllabus.pdf"]],
            "folders": [
                _content_link("_2_1", "Tutorials"),  # 顶层菜单链接，应跳过
                _content_link("_3_1", "Assignments"),
            ],
        },
        url_b: {
            "files": [["https://bb/f/a1", "Assignment_1.pdf"]],
            "folders": [_content_link("_4_1", "Week 1")],
        },
        url_c: {
            "files": [["https://bb/f/solution", "solution.pdf"]],
            "folders": [],
        },
        url_d: {
            "files": [["https://bb/f/handout", "handout.pdf"]],
            "folders": [],
        },
    }
    visited: set[str] = set()
    page = _FakeFolderPage(pages)

    a_items = find_files(
        page,  # type: ignore[arg-type]
        url_a,
        "Content",
        1,
        2,
        DEFAULT_KEYWORDS,
        visited,
        menu_ids=menu_ids,
    )

    assert url_b not in visited  # 顶层菜单没有被 A 的递归吞掉
    assert [(item.name, item.category) for item in a_items] == [
        ("Syllabus.pdf", "lectures"),
        ("solution.pdf", "assignments"),
    ]

    b_items = find_files(
        page,  # type: ignore[arg-type]
        url_b,
        "Tutorials",
        1,
        2,
        DEFAULT_KEYWORDS,
        visited,
        menu_ids=menu_ids,
    )

    assert [(item.name, item.category) for item in b_items] == [
        ("Assignment_1.pdf", "assignments"),
        ("handout.pdf", "tutorials"),
    ]


def test_status_area_walk_skips_menu_links_and_reaches_subfolders() -> None:
    """status 收集提交入口时也要排除顶层菜单，避免后续内容区的子文件夹漏掉。"""
    from bb_sync.blackboard import status

    class _FakeStatusPage:
        def __init__(self) -> None:
            self.url = ""

        def goto(self, url: str, **kwargs):
            self.url = url

            class _Resp:
                status = 200

            return _Resp()

        def wait_for_timeout(self, *args, **kwargs) -> None:
            return None

        def eval_on_selector_all(self, selector: str, script: str = ""):
            if "uploadAssignment" in selector:
                if self.url == url_c:
                    return [
                        {
                            "href": "https://bb/webapps/assignment/uploadAssignment"
                            "?course_id=_1_1&content_id=_9_1",
                            "text": "HW1",
                            "title": "",
                        }
                    ]
                return []
            if "listContent.jsp" in selector:
                if self.url == url_a:
                    return [{"href": _content_link("_2_1", "B")[0], "text": "B", "title": ""}]
                if self.url == url_b:
                    return [{"href": _content_link("_3_1", "HW1")[0], "text": "HW1", "title": ""}]
            return []

    url_a = "https://bb/a"
    url_b = "https://bb/b"
    url_c = _content_link("_3_1", "HW1")[0]
    page = _FakeStatusPage()
    links: list = []
    seen: set[str] = set()
    visited: set[str] = set()
    menu_ids = {"_1_1", "_2_1"}

    status._collect_area_links(
        page,  # type: ignore[arg-type]
        url_a,
        1,
        2,
        visited,
        links,
        seen,
        menu_ids=menu_ids,
    )
    status._collect_area_links(
        page,  # type: ignore[arg-type]
        url_b,
        1,
        2,
        visited,
        links,
        seen,
        menu_ids=menu_ids,
    )

    assert [link.content_id for link in links] == ["_9_1"]


def test_make_slug_with_code() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import make_slug

    c = Course(bb_id="_1_1", title="CSC5010: Deep Learning and Their Applications_L01")
    slug = make_slug(c)
    assert slug.startswith("CSC5010_")
    assert len(slug) <= 40 + len("CSC5010_")
    assert " " not in slug


def test_make_slug_skips_stop_words() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import make_slug

    c = Course(bb_id="_1_1", title="DDA5002 The Foundations of Data Science")
    slug = make_slug(c)
    assert "THE" not in slug.upper()
    assert slug.startswith("DDA5002")


def test_make_slug_without_code_sanitizes_title() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import make_slug

    c = Course(bb_id="_1_1", title="随便 课程 / name")
    slug = make_slug(c)
    assert "/" not in slug
    assert slug  # 非空


def test_sanitize_filename_strips_illegal_chars() -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    assert sanitize_filename('a/b\\c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"


def test_sanitize_filename_truncates_and_defaults() -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    assert len(sanitize_filename("x" * 500)) == 150
    assert sanitize_filename("   ") == "untitled"


def test_sanitize_filename_normalizes_unicode() -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    # 全角字符 NFKC 归一为半角
    assert sanitize_filename("ＡＢＣ") == "ABC"


def test_sanitize_filename_cleans_nul_and_ascii_control_chars() -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    assert sanitize_filename("bad\x00name.pdf") == "bad_name.pdf"
    assert sanitize_filename("lec\t1\npart\r2\x01\x1f.pdf") == "lec_1_part_2_.pdf"


def test_sanitize_filename_strips_trailing_spaces_and_dots_after_truncation() -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    assert sanitize_filename("report. ") == "report"
    assert sanitize_filename("...") == "untitled"
    # 截断到 150 字符后若末位恰好是句点或空格，也必须一并剥离
    truncated = sanitize_filename("a" * 149 + ".pdf")
    assert truncated == "a" * 149
    assert not truncated.endswith((".", " "))
    truncated_space = sanitize_filename("a" * 149 + " b.pdf")
    assert truncated_space == "a" * 149


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("CON", "CON_"),
        ("con.txt", "con_.txt"),
        ("NUL.tar.gz", "NUL_.tar.gz"),
        ("PRN", "PRN_"),
        ("aux.pdf", "aux_.pdf"),
        ("COM1", "COM1_"),
        ("com9.zip", "com9_.zip"),
        ("LPT1.docx", "LPT1_.docx"),
        ("lpt9", "lpt9_"),
        ("CON .txt", "CON _.txt"),
        ("COM0.txt", "COM0.txt"),
        ("CONSOLE.pdf", "CONSOLE.pdf"),
    ],
)
def test_sanitize_filename_handles_windows_reserved_device_names(raw: str, expected: str) -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    assert sanitize_filename(raw) == expected


# ---------------------------------------------------------------- 等待策略


class _FakeWaitPage:
    """只实现 ``_wait_for_content`` 会用到的三个方法，并记录调用顺序。"""

    def __init__(self, *, has_selector: bool = True) -> None:
        self.calls: list[tuple] = []
        self._has_selector = has_selector

    def wait_for_selector(self, selector, timeout=None, state=None):
        self.calls.append(("selector", selector, timeout, state))
        if not self._has_selector:
            from playwright.sync_api import TimeoutError as PWTimeout

            raise PWTimeout("not found")

    def wait_for_load_state(self, state=None, timeout=None):
        self.calls.append(("load_state", state, timeout))

    def wait_for_timeout(self, ms):
        self.calls.append(("settle", ms))


def test_wait_for_content_settles_after_selector() -> None:
    from bb_sync.blackboard.scraper import _wait_for_content

    page = _FakeWaitPage()
    _wait_for_content(page, "a.x", 3500)  # type: ignore[arg-type]

    kinds = [call[0] for call in page.calls]
    assert kinds == ["selector", "load_state", "settle"]
    assert page.calls[0][2] == 3500  # 关键元素等待上限 = 原来的固定等待
    assert page.calls[1][1] == "networkidle"
    assert 0 <= page.calls[1][2] <= 3500  # 网络空闲等待不超过剩余预算
    assert 0 <= page.calls[2][1] <= 300  # settle 不超过剩余预算


def test_wait_for_content_missing_selector_does_not_wait_twice() -> None:
    from bb_sync.blackboard.scraper import _wait_for_content

    page = _FakeWaitPage(has_selector=False)
    _wait_for_content(page, "a.x", 1000)  # type: ignore[arg-type]

    # 选择器未出现时 wait_for_selector 已耗尽 timeout，不能再叠加第二次等待
    assert [call[0] for call in page.calls] == ["selector"]
