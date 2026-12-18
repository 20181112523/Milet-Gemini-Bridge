import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gemini_bridge.project_registry import Projects
from gemini_bridge import project_tree
from gemini_bridge.project_tree import search


class ProjectSearchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        if os.name == "nt":
            self.enterContext(patch.object(Path, "home", return_value=root / "_fake_home"))
            self.enterContext(patch.dict(os.environ, {
                "LOCALAPPDATA": str(root / "_local"),
                "APPDATA": str(root / "_roaming"),
            }))
        self.project = root / "测试 项目"
        self.project.mkdir()
        state = root / "state"
        state.mkdir()
        config = state / "projects.json"
        config.write_text(json.dumps({"default": "demo", "projects": {
            "demo": {"root": str(self.project), "instructions": [], "tasks": {}}}}))
        self.projects = Projects(config, root, state)
        sub = self.project / "资料"
        sub.mkdir()
        (self.project / ".gitignore").write_text("*.txt\nprivate/\n", encoding="utf-8")
        (sub / ".gitignore").write_text("!你好.txt\n", encoding="utf-8")
        (sub / "你好.txt").write_text("Windows 中文\n", encoding="utf-8")
        (sub / "ignore.txt").write_text("Windows hidden\n")
        (sub / "private").mkdir()
        (sub / "private" / "你好.txt").write_text("Windows hidden\n")

    def hits(self, mode, query, under=".", include=False):
        return search(self.projects, None, None, mode, query, under, "*.txt", False, include, 0, 40)["matches"]

    def test_plain_directory_and_missing_git(self):
        for absent in (False, True):
            with self.subTest(absent=absent), patch.dict("os.environ", {
                    "GEMINI_GIT_BIN": str(self.project / "missing-git")} if absent else {}):
                self.assertEqual(self.hits("name", "*"), [{"path": "资料/你好.txt"}])
                self.assertEqual(self.hits("text", "windows", "资料"), [
                    {"path": "资料/你好.txt", "line": 1, "column": 1, "excerpt": "Windows 中文"}])
                self.assertEqual(len(self.hits("text", "windows", include=True)), 3)

    def test_utf8_bom_on_first_ignore_rule(self):
        (self.project / ".gitignore").write_text("*.txt\nprivate/\n", encoding="utf-8-sig")
        with patch.dict("os.environ", {"GEMINI_GIT_BIN": str(self.project / "missing-git")}):
            self.assertEqual(self.hits("name", "*"), [{"path": "资料/你好.txt"}])

    def test_missing_git_in_checkout(self):
        (self.project / ".git").mkdir()
        (self.project / ".git" / "private.txt").write_text("Windows")
        with patch.dict("os.environ", {"GEMINI_GIT_BIN": str(self.project / "missing-git")}):
            self.assertEqual(self.projects.checkouts(self.project), {})
            self.assertEqual(self.projects.describe()["checkout"], str(self.project))
            self.assertEqual(self.hits("name", "*"), [{"path": "资料/你好.txt"}])
            self.assertNotIn(".git/private.txt", [r["path"] for r in self.hits("name", "*", include=True)])

    def test_regex_search_validation_and_safety(self):
        code = self.project / "app.py"
        code.write_text(
            "def alpha_one():\n    return 1\n\ndef beta_two():\n    return 2\n",
            encoding="utf-8",
        )
        res = search(
            self.projects, None, None, "text", r"def\s+[a-z]+_[a-z]+\(\):",
            ".", "*.py", False, False, 0, 40, regex=True,
        )
        self.assertTrue(res["regex"])
        self.assertFalse(res["group_by_file"])
        self.assertEqual([m["line"] for m in res["matches"]], [1, 4])

        # Name mode with regex
        name_res = search(
            self.projects, None, None, "name", r"^app\.py$",
            ".", "*", True, False, 0, 40, regex=True,
        )
        self.assertEqual(name_res["matches"], [{"path": "app.py"}])

        # Safe regexes with alternation or char classes containing '+' are allowed
        alt_res = search(
            self.projects, None, None, "text", r"(alpha|beta)_(one|two)",
            ".", "*.py", False, False, 0, 40, regex=True,
        )
        self.assertEqual(len(alt_res["matches"]), 2)
        char_class = search(
            self.projects, None, None, "text", r"[a+]+",
            ".", "*.py", False, False, 0, 40, regex=True,
        )
        self.assertTrue(char_class["matches"])

        # Invalid regex raises friendly ValueError
        with self.assertRaisesRegex(ValueError, "Invalid regular expression"):
            search(self.projects, None, None, "text", "[unclosed", ".", "*", False, False, 0, 40, regex=True)

        # Nested quantifiers and adjacent dot-wildcard loops are rejected to prevent ReDoS
        for bad in (r"(a+)+$", r"((a*)*)", r"(a+){2,}", r".*.*alpha"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "nested quantifiers"):
                search(self.projects, None, None, "text", bad, ".", "*", False, False, 0, 40, regex=True)

        # Oversized single lines are skipped safely in regex mode
        huge = self.project / "minified.py"
        huge.write_text("x" * (project_tree.MAX_REGEX_LINE_CHARS + 10) + " alpha_one\n", encoding="utf-8")
        skipped_res = search(
            self.projects, None, None, "text", r"alpha_one",
            ".", "minified.py", False, False, 0, 40, regex=True,
        )
        self.assertEqual(skipped_res["matches"], [])
        self.assertEqual(skipped_res["files_skipped_so_far"], 1)

        # Timeout budget raises clear error
        with patch.object(project_tree, "REGEX_SEARCH_TIMEOUT", -1.0):
            with self.assertRaisesRegex(ValueError, "timed out"):
                search(self.projects, None, None, "text", r"alpha", ".", "*.py", False, False, 0, 40, regex=True)

    def test_group_by_file_aggregates_and_paginates(self):
        (self.project / "one.py").write_text("token = 1\ntoken = 2\ntoken = 3\n", encoding="utf-8")
        (self.project / "two.py").write_text("other = 0\nTOKEN = 9\n", encoding="utf-8")
        (self.project / "three.py").write_text("token = 5\n", encoding="utf-8")

        page1 = search(
            self.projects, None, None, "text", r"token\s*=",
            ".", "*.py", False, False, 0, 2, regex=True, group_by_file=True,
        )
        self.assertTrue(page1["group_by_file"])
        self.assertEqual(page1["next_offset"], 2)
        self.assertEqual(page1["matches"], [
            {"path": "one.py", "match_count": 3, "first_line": 1, "first_column": 1, "excerpt": "token = 1"},
            {"path": "three.py", "match_count": 1, "first_line": 1, "first_column": 1, "excerpt": "token = 5"},
        ])

        page2 = search(
            self.projects, None, None, "text", r"token\s*=",
            ".", "*.py", False, False, 2, 2, regex=True, group_by_file=True,
        )
        self.assertIsNone(page2["next_offset"])
        self.assertEqual(page2["matches"], [
            {"path": "two.py", "match_count": 1, "first_line": 2, "first_column": 1, "excerpt": "TOKEN = 9"},
        ])

    def test_search_single_file_under_scope(self):
        sub = self.project / "sub"
        sub.mkdir()
        target = sub / "target.py"
        other = sub / "other.py"
        target.write_text("alpha = 1\ntarget_hit = 2\n", encoding="utf-8")
        other.write_text("target_hit = 99\n", encoding="utf-8")

        text_res = search(
            self.projects, None, None, "text", "target_hit",
            "sub/target.py", "*", False, False, 0, 40,
        )
        self.assertEqual(len(text_res["matches"]), 1)
        self.assertEqual(text_res["matches"][0]["path"], "sub/target.py")
        self.assertEqual(text_res["matches"][0]["line"], 2)

        name_res = search(
            self.projects, None, None, "name", "target",
            "sub/target.py", "*", False, False, 0, 40,
        )
        self.assertEqual(name_res["matches"], [{"path": "sub/target.py"}])

        with self.assertRaisesRegex(ValueError, "existing file or directory"):
            search(self.projects, None, None, "text", "x", "sub/missing.py", "*", False, False, 0, 40)

        git_dir = self.project / ".git"
        git_dir.mkdir(exist_ok=True)
        (git_dir / "config").write_text("target_hit = secret\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            search(
                self.projects, None, None, "text", "target_hit",
                ".git/config", "*", False, False, 0, 40,
            )
