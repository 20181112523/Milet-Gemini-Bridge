"""Whole-disk access (drive-root projects) opt-in switch tests."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from gemini_bridge.i18n import t
from gemini_bridge.desktop_ui import DesktopBridgeApi
from gemini_bridge.native_host import dispatch
from gemini_bridge.permission_scope import Resolver
from gemini_bridge.settings import (
    LOCAL_SETTINGS_FILE,
    drive_roots_allowed,
    is_drive_root,
    set_drive_roots_allowed,
    state_lock,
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
        self.assertTrue(is_drive_root(self.state.anchor))
        self.assertFalse(is_drive_root(self.state))
        self.assertFalse(is_drive_root("."))
        if os.name == "nt":
            for value in ("C:\\", "D:/", "c:/"):
                self.assertTrue(is_drive_root(value), value)
            self.assertFalse(is_drive_root("D:/codes"))

    def test_invalid_settings_fail_closed(self):
        path = self.state / LOCAL_SETTINGS_FILE
        for raw in ('{"allow_drive_roots":"false"}', '{"allow_drive_roots":1}', '[]', '{'):
            path.write_text(raw, encoding="utf-8")
            self.assertFalse(drive_roots_allowed(self.state), raw)

    def test_live_update_preserves_unrelated_settings(self):
        path = self.state / LOCAL_SETTINGS_FILE
        path.write_text('{"other": 1}', encoding="utf-8")
        with state_lock(self.state):
            set_drive_roots_allowed(self.state, True)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"other": 1, "allow_drive_roots": True})


class DriveRootScopeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"
        self.state.mkdir()
        self.disk = self.state.anchor
        self.project = Path(temp.name) / "practice"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("GEMINI_BRIDGE_ALLOW_DRIVE_ROOTS", None)
        config = {
            "default": "disk",
            "projects": {
                "disk": {"root": self.disk, "instructions": [], "tasks": {}},
                "practice": {"root": str(self.project), "instructions": [], "tasks": {}},
            },
        }
        store = SimpleNamespace(directory=self.state, read_tx=MagicMock(), policy=lambda *args: (0, {}))
        self.resolver = Resolver(StubProjects(config), store, {})

    def test_disabled_excludes_drive_root_and_reports_clear_error(self):
        roots = self.resolver.project_roots(self.resolver.projects.checkouts)
        self.assertEqual(set(roots), {"practice"})
        self.assertEqual(self.resolver.owner(self.project / "a.txt"), "practice")
        with self.assertRaises(PermissionError) as ctx:
            self.resolver.owner(self.state.parent / "elsewhere.txt")
        self.assertEqual(str(ctx.exception), t("approval.scope.drive_root_disabled", directory=self.state))

    def test_enabled_allows_drive_root_with_most_specific_owner(self):
        set_drive_roots_allowed(self.state, True)
        roots = self.resolver.project_roots(self.resolver.projects.checkouts)
        self.assertEqual(set(roots), {"disk", "practice"})
        self.assertEqual(self.resolver.owner(self.project / "a.txt"), "practice")
        self.assertEqual(self.resolver.owner(self.state.parent / "elsewhere.txt"), "disk")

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
            workspace_root(self.disk, guard, [], directory=self.state)
        self.assertEqual(ctx.exception.code, "drive_root_disabled")
        set_drive_roots_allowed(self.state, True)
        root = workspace_root(self.disk, guard, [], directory=self.state)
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
        self.assertFalse(reply["data"]["driveRootsLocked"])
        dash = dispatch({"v": 1, "op": "dashboard.get"}, directory=self.state)
        self.assertTrue(dash["ok"])
        self.assertTrue(dash["data"]["driveRootsAllowed"])
        self.assertFalse(dash["data"]["driveRootsLocked"])
        reply = dispatch({"v": 1, "op": "access.setDriveRoots", "allowed": False}, directory=self.state)
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["data"]["driveRootsAllowed"])

    def test_rejects_non_boolean(self):
        reply = dispatch({"v": 1, "op": "access.setDriveRoots", "allowed": "yes"}, directory=self.state)
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["code"], "invalid_request")

    def test_override_never_writes_hidden_preference(self):
        for setting in ("0", "1", "invalid"):
            with patch.dict(os.environ, {"GEMINI_BRIDGE_ALLOW_DRIVE_ROOTS": setting}):
                allowed = setting == "1"
                self.assertEqual(set_drive_roots_allowed(self.state, not allowed), allowed)
                reply = dispatch({"v": 1, "op": "access.setDriveRoots", "allowed": not allowed}, directory=self.state)
                self.assertEqual(reply["data"], {"driveRootsAllowed": allowed, "driveRootsLocked": True})
                dash = dispatch({"v": 1, "op": "dashboard.get"}, directory=self.state)
                self.assertTrue(dash["data"]["driveRootsLocked"])
                self.assertEqual(dash["data"]["driveRootsAllowed"], allowed)
                self.assertFalse((self.state / LOCAL_SETTINGS_FILE).exists())

    def test_desktop_retry_offline(self):
        api = DesktopBridgeApi(self.state)
        result = api.add_folder_path(self.state.anchor)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "drive_root_disabled")
        self.assertEqual(result["path"], self.state.anchor)
        self.assertTrue(api.dispatch({"v": 1, "op": "access.setDriveRoots", "allowed": True})["ok"])
        self.assertTrue(api.add_folder_path(result["path"])["ok"])

    def test_live_service_override_takes_precedence_over_native_host(self):
        (self.state / "control.sqlite3").touch()
        with patch("gemini_bridge.native_host.health", return_value=("test", {})), \
             patch("gemini_bridge.native_host.Store") as store:
            store.return_value.catalog.return_value = {
                "workspaceEndpoint": {"driveRootsOverride": False}, "projects": {},
            }
            store.return_value.dashboard.return_value = {}
            store.return_value.list_notes.return_value = []
            store.return_value.list_chat_sessions.return_value = []
            api = DesktopBridgeApi(self.state)
            requests = [{"op": "access.setDriveRoots", "allowed": True}, {"op": "dashboard.get"}]
            for request in requests:
                data = api.dispatch({"v": 1, **request})["data"]
                self.assertTrue(data["driveRootsLocked"])
                self.assertFalse(data["driveRootsAllowed"])
            self.assertFalse((self.state / LOCAL_SETTINGS_FILE).exists())

    def test_dashboard_marks_disabled_drive_root_projects(self):
        (self.state / "projects.json").write_text(json.dumps({
            "default": "disk",
            "projects": {"disk": {"root": self.state.anchor, "instructions": [], "tasks": {}},
                         "normal": {"root": str(self.state / "normal"), "instructions": [], "tasks": {}}},
        }), encoding="utf-8")
        dash = dispatch({"v": 1, "op": "dashboard.get"}, directory=self.state)
        self.assertTrue(dash["ok"])
        self.assertFalse(dash["data"]["driveRootsAllowed"])
        self.assertTrue(dash["data"]["projects"][0]["driveRootDisabled"])
        self.assertNotIn("driveRootDisabled", dash["data"]["projects"][1])
        set_drive_roots_allowed(self.state, True)
        dash = dispatch({"v": 1, "op": "dashboard.get"}, directory=self.state)
        self.assertNotIn("driveRootDisabled", dash["data"]["projects"][0])
