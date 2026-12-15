"""Whole-disk access (drive-root projects) opt-in switch tests."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gemini_bridge.i18n import t
from gemini_bridge.native_host import dispatch
from gemini_bridge.permission_scope import Resolver
from gemini_bridge.settings import (
    LOCAL_SETTINGS_FILE,
    drive_roots_allowed,
    is_drive_root,
    set_drive_roots_allowed,
)
from gemini_bridge.workspace_admin import WorkspaceError, workspace_root


class StubProjects:
    """Minimal Projects interface for Resolver tests; avoids relying on the real disk layout."""

    def __init__(self, config):
        self.config = config
        self.guard = lambda value: Path(value)
        self.protected = []

    def checkouts(self, main):
        return {}

    def path(self, checkout, value):
        checkout = Path(checkout)
        target = Path(value)
        if not target.is_absolute():
            target = checkout / target
        if not target.is_relative_to(checkout):
            raise PermissionError("Path must stay in the selected checkout.")
        return target

    def select(self, project=None, worktree=None, *, checkouts=None):
        name = project or self.config["default"]
        spec = self.config["projects"].get(name)
        if not spec:
            raise ValueError(f"Unknown project {name!r}")
        return name, spec, Path(spec["root"])


class DriveRootsSettingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("GEMINI_BRIDGE_ALLOW_DRIVE_ROOTS", None)

    def test_default_off_and_roundtrip(self):
        self.assertFalse(drive_roots_allowed(self.state))
        self.assertFalse((self.state / LOCAL_SETTINGS_FILE).exists())
        set_drive_roots_allowed(self.state, True)
        self.assertTrue(drive_roots_allowed(self.state))
        data = json.loads((self.state / LOCAL_SETTINGS_FILE).read_text(encoding="utf-8"))
        self.assertEqual(data["allow_drive_roots"], True)
        set_drive_roots_allowed(self.state, False)
        self.assertFalse(drive_roots_allowed(self.state))

    def test_env_override(self):
        set_drive_roots_allowed(self.state, True)
        with patch.dict(os.environ, {"GEMINI_BRIDGE_ALLOW_DRIVE_ROOTS": "0"}):
            self.assertFalse(drive_roots_allowed(self.state))
        set_drive_roots_allowed(self.state, False)
        with patch.dict(os.environ, {"GEMINI_BRIDGE_ALLOW_DRIVE_ROOTS": "1"}):
            self.assertTrue(drive_roots_allowed(self.state))

    def test_setter_requires_bool(self):
        with self.assertRaises(ValueError):
            set_drive_roots_allowed(self.state, "yes")

    def test_is_drive_root(self):
        for value in ("C:\\", "D:/", "c:/"):
            self.assertTrue(is_drive_root(value), value)
        self.assertFalse(is_drive_root("D:\\codes"))
        self.assertFalse(is_drive_root("D:/codes"))


@unittest.skipUnless(os.name == "nt", "drive-root semantics are Windows-specific")
class DriveRootScopeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"
        self.state.mkdir()
        self.project = Path(temp.name) / "practice"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("GEMINI_BRIDGE_ALLOW_DRIVE_ROOTS", None)
        config = {
            "default": "disk",
            "projects": {
                "disk": {"root": "C:/", "instructions": [], "tasks": {}},
                "practice": {"root": str(self.project), "instructions": [], "tasks": {}},
            },
        }
        self.resolver = Resolver(StubProjects(config), SimpleNamespace(directory=self.state), {})

    def test_disabled_excludes_drive_root_and_reports_clear_error(self):
        roots = self.resolver.project_roots({})
        self.assertEqual(set(roots), {"practice"})
        self.assertEqual(self.resolver.owner(self.project / "a.txt"), "practice")
        with self.assertRaises(PermissionError) as ctx:
            self.resolver.owner(Path("C:/elsewhere/a.txt"))
        self.assertEqual(str(ctx.exception), t("approval.scope.drive_root_disabled", directory=self.state))

    def test_enabled_allows_drive_root_with_most_specific_owner(self):
        set_drive_roots_allowed(self.state, True)
        roots = self.resolver.project_roots({})
        self.assertEqual(set(roots), {"disk", "practice"})
        self.assertEqual(self.resolver.owner(self.project / "a.txt"), "practice")
        self.assertEqual(self.resolver.owner(Path("C:/elsewhere/a.txt")), "disk")

    def test_resolve_rejects_disabled_drive_root_project(self):
        with self.assertRaises(PermissionError) as ctx:
            self.resolver.resolve("cid", "file_access_scope", {"project": "disk"})
        self.assertEqual(str(ctx.exception), t("approval.scope.drive_root_disabled", directory=self.state))
        with self.assertRaises(PermissionError):
            self.resolver.resolve("cid", "file_access_scope", {})
        scope = self.resolver.resolve("cid", "file_access_scope", {"project": "practice"})
        self.assertEqual(scope.project, "practice")

    def test_resolve_allows_drive_root_after_enable(self):
        set_drive_roots_allowed(self.state, True)
        scope = self.resolver.resolve("cid", "file_access_scope", {"project": "disk"})
        self.assertEqual(scope.project, "disk")

    def test_workspace_root_requires_allow_flag(self):
        guard = lambda value: Path(value)  # noqa: E731
        with self.assertRaises(WorkspaceError) as ctx:
            workspace_root("C:/", guard, [], directory=self.state)
        self.assertEqual(ctx.exception.code, "drive_root_disabled")
        set_drive_roots_allowed(self.state, True)
        root = workspace_root("C:/", guard, [], directory=self.state)
        self.assertTrue(is_drive_root(root))


class NativeHostDriveRootsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("GEMINI_BRIDGE_ALLOW_DRIVE_ROOTS", None)

    def test_set_and_dashboard_roundtrip(self):
        reply = dispatch({"v": 1, "op": "access.setDriveRoots", "allowed": True}, directory=self.state)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["data"]["driveRootsAllowed"])
        dash = dispatch({"v": 1, "op": "dashboard.get"}, directory=self.state)
        self.assertTrue(dash["ok"])
        self.assertTrue(dash["data"]["driveRootsAllowed"])
        reply = dispatch({"v": 1, "op": "access.setDriveRoots", "allowed": False}, directory=self.state)
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["data"]["driveRootsAllowed"])

    def test_rejects_non_boolean(self):
        reply = dispatch({"v": 1, "op": "access.setDriveRoots", "allowed": "yes"}, directory=self.state)
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["code"], "invalid_request")

    @unittest.skipUnless(os.name == "nt", "drive-root semantics are Windows-specific")
    def test_dashboard_marks_disabled_drive_root_projects(self):
        (self.state / "projects.json").write_text(json.dumps({
            "default": "disk",
            "projects": {"disk": {"root": "C:\\", "instructions": [], "tasks": {}}},
        }), encoding="utf-8")
        dash = dispatch({"v": 1, "op": "dashboard.get"}, directory=self.state)
        self.assertTrue(dash["ok"])
        self.assertFalse(dash["data"]["driveRootsAllowed"])
        self.assertTrue(dash["data"]["projects"][0]["driveRootDisabled"])
