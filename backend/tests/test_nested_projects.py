"""Tests for nested workspace registration and most-specific ownership resolution."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gemini_bridge.cli import edit_projects
from gemini_bridge.permission_scope import Resolver
from gemini_bridge.settings import read_json


class _StubProjects:
    def __init__(self, config):
        self.config = config

    def guard(self, value):
        return Path(value)

    def checkouts(self, root):
        return {Path(root)}

    def path(self, checkout, raw):
        return Path(raw)


class NestedProjectsTests(unittest.TestCase):
    def _resolver(self, state_dir: Path, projects_map: dict):
        stub = _StubProjects({"projects": projects_map, "default": next(iter(projects_map), None)})
        return Resolver(stub, SimpleNamespace(directory=state_dir), {})

    def test_owner_prefers_most_specific_nested_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            state_dir = base / "state"
            state_dir.mkdir()
            parent = base / "monorepo"
            child = parent / "packages" / "web"
            (child / "src").mkdir(parents=True)
            (parent / "docs").mkdir()

            resolver = self._resolver(
                state_dir,
                {
                    "mono": {"root": str(parent), "instructions": [], "tasks": {}},
                    "web": {"root": str(child), "instructions": [], "tasks": {}},
                },
            )

            self.assertEqual(resolver.owner(child / "src" / "index.ts"), "web")
            self.assertEqual(resolver.owner(child), "web")
            self.assertEqual(resolver.owner(parent / "docs" / "readme.md"), "mono")
            # Parent directory itself contains child checkout, but belongs to "mono".
            self.assertEqual(resolver.owner(parent), "mono")
            # Unregistered ancestor merely containing registered checkouts is rejected.
            with self.assertRaises(PermissionError):
                resolver.owner(base)
            # Completely unrelated path is rejected.
            with self.assertRaises(PermissionError):
                resolver.owner(base / "other" / "file.txt")

    def test_owner_rejects_ambiguous_duplicate_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            state_dir = base / "state"
            state_dir.mkdir()
            repo = base / "repo"
            repo.mkdir()

            resolver = self._resolver(
                state_dir,
                {
                    "a": {"root": str(repo), "instructions": [], "tasks": {}},
                    "b": {"root": str(repo), "instructions": [], "tasks": {}},
                },
            )
            with self.assertRaises(PermissionError):
                resolver.owner(repo / "file.txt")

    def test_cli_allows_nested_roots_but_rejects_exact_duplicate_under_new_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            state_dir = base / "state"
            state_dir.mkdir()
            parent = base / "workspace"
            child = parent / "subrepo"
            child.mkdir(parents=True)

            add_parent = SimpleNamespace(
                command="add", path=parent, name="parent", default=True, replace=False, tasks_file=None
            )
            add_child = SimpleNamespace(
                command="add", path=child, name="child", default=False, replace=False, tasks_file=None
            )
            with patch(
                "gemini_bridge.files.build_path_guard",
                return_value=(lambda v: Path(v).resolve(), (state_dir,)),
            ):
                edit_projects(state_dir, add_parent)
                edit_projects(state_dir, add_child)

                saved = read_json(state_dir / "projects.json", {})
                self.assertIn("parent", saved["projects"])
                self.assertIn("child", saved["projects"])

                # Registering the exact same root under another name must fail.
                dup_child = SimpleNamespace(
                    command="add", path=child, name="child-dup", default=False, replace=False, tasks_file=None
                )
                with self.assertRaises(ValueError):
                    edit_projects(state_dir, dup_child)


if __name__ == "__main__":
    unittest.main()
