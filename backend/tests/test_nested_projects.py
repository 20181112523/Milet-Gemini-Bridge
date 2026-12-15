"""Tests for nested workspace registration and most-specific ownership resolution."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gemini_bridge.cli import edit_projects
from gemini_bridge.control_store import Store
from gemini_bridge.permission_scope import Resolver
from gemini_bridge.project_registry import Projects, find_git, git
from gemini_bridge.settings import read_json, write_json
from gemini_bridge.workspace_admin import WorkspaceAdmin, WorkspaceError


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

    @unittest.skipUnless(find_git(), "Requires Git worktrees")
    def test_cli_and_native_reject_two_owners_of_one_worktree_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            if os.name == "nt":
                self.enterContext(patch.object(Path, "home", return_value=base / "_fake_home"))
                self.enterContext(patch.dict(os.environ, {
                    "LOCALAPPDATA": str(base / "_local"), "APPDATA": str(base / "_roaming"),
                }))
            repo, linked = base / "main repo", base / "linked checkout"
            repo.mkdir()
            git(repo, "init")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-m", "initial")
            git(repo, "worktree", "add", "--detach", str(linked))
            self.assertTrue((linked / ".git").is_file())

            for first, second in ((repo, linked), (linked, repo)):
                with self.subTest(first=first):
                    state = base / ("state-" + first.name)
                    state.mkdir()
                    registry = state / "projects.json"
                    write_json(registry, {"projects": {}, "default": None})

                    def add(path, name, replace=False):
                        return edit_projects(state, SimpleNamespace(
                            command="add", path=path, name=name, default=False, replace=replace, tasks_file=None
                        ))

                    add(first, "first")
                    add(first, "first", replace=True)
                    child = first / "packages"
                    child.mkdir()
                    add(child, "packages")
                    # A legacy entry may use a non-canonical spelling of the same root.
                    config = read_json(registry, {})
                    config["projects"]["first"]["root"] = (
                        str(first).swapcase() if os.name == "nt" else str(child / "..")
                    )
                    write_json(registry, config)
                    with self.assertRaises(ValueError):
                        add(first, "alias")
                    with self.assertRaises(WorkspaceError) as err:
                        add(second, "second")
                    self.assertEqual(err.exception.code, "project_conflict")

                    projects = Projects(registry, base, state)
                    store = Store(state / "control.sqlite3")
                    store.register_catalog("fixture", config, {})
                    admin = WorkspaceAdmin(projects, store, "fixture", registry, write_json)
                    self.assertEqual(admin.add(str(first), "alias")["id"], "first")
                    with self.assertRaises(WorkspaceError) as err:
                        admin.add(str(second), "second")
                    self.assertEqual(err.exception.code, "project_conflict")
                    self.assertEqual(read_json(registry, {}), config)
                    nested = child / "independent"
                    nested.mkdir()
                    git(nested, "init")
                    self.assertEqual(admin.add(str(nested), "nested")["id"], "nested")

    def test_cli_allows_nested_roots_but_rejects_exact_duplicate_under_new_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            state_dir = base / "state"
            state_dir.mkdir()
            write_json(state_dir / "projects.json", {"projects": {}, "default": None})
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
