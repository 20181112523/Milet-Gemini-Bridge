import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gemini_bridge import desktop_auto
from gemini_bridge.control_store import Store
from gemini_bridge.native_host import dispatch


class DefaultPolicySettingsTest(unittest.TestCase):
    def test_defaults_to_deny_everything(self):
        settings = desktop_auto.sanitize_ui_settings({})
        self.assertEqual(
            settings["defaultPolicy"],
            {
                "read": "deny", "write": "deny", "delete": "deny", "push": "deny",
                "power": "deny", "command": "deny", "commandAllowPrefixes": [],
            },
        )

    def test_keeps_valid_modes_and_filters_prefixes(self):
        settings = desktop_auto.sanitize_ui_settings({
            "defaultPolicy": {
                "read": "allow", "write": "ask", "command": "bogus", "delete": "deny",
                "push": "allow", "power": "ask",
                "commandAllowPrefixes": ["git ", "", 3, "npm"],
            },
        })
        policy = settings["defaultPolicy"]
        self.assertEqual(policy["read"], "allow")
        self.assertEqual(policy["write"], "ask")
        self.assertEqual(policy["command"], "deny")
        self.assertEqual(policy["delete"], "deny")
        self.assertEqual(policy["push"], "allow")
        self.assertEqual(policy["power"], "ask")
        self.assertEqual(policy["commandAllowPrefixes"], ["git", "npm"])

    def test_style_theme_defaults_to_apple_and_rejects_unknown(self):
        self.assertEqual(desktop_auto.sanitize_ui_settings({})["styleTheme"], "apple")
        self.assertEqual(desktop_auto.sanitize_ui_settings({"styleTheme": " Notion "})["styleTheme"], "notion")
        self.assertEqual(desktop_auto.sanitize_ui_settings({"styleTheme": "claude"})["styleTheme"], "claude")
        self.assertEqual(desktop_auto.sanitize_ui_settings({"styleTheme": "neon"})["styleTheme"], "apple")

    def test_save_roundtrip_keeps_other_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            previous = desktop_auto.load_ui_settings(directory)
            desktop_auto.save_ui_settings(directory, {
                **previous, "soundVolume": 35, "defaultPolicy": {"read": "allow", "write": "ask"},
            })
            loaded = desktop_auto.load_ui_settings(directory)
            self.assertEqual(loaded["soundVolume"], 35)
            self.assertEqual(loaded["defaultPolicy"]["read"], "allow")
            self.assertEqual(loaded["defaultPolicy"]["write"], "ask")
            self.assertEqual(loaded["defaultPolicy"]["command"], "deny")


class ApplyDefaultPolicyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.store = Store(self.directory / "control.sqlite3")
        self.store.sync_links("inst", {"cid-a": "Gemini", "cid-b": "Gemini 2"})

    def policy(self, cid, project):
        with self.store.read_tx() as db:
            return Store.policy(db, cid, project)

    def test_new_workspace_inherits_policy_for_every_linked_connection(self):
        defaults = {
            "read": "allow", "write": "ask", "delete": "deny", "push": "deny",
            "power": "ask", "command": "allow", "commandAllowPrefixes": ["git status"],
        }
        applied = self.store.apply_default_policy("inst", "demo", defaults, commands=True)
        self.assertEqual(applied, 2)
        for cid in ("cid-a", "cid-b"):
            revision, policy = self.policy(cid, "demo")
            self.assertEqual(revision, 1)
            self.assertEqual(policy["connectionId"], cid)
            self.assertEqual(policy["read"], "allow")
            self.assertEqual(policy["write"], "ask")
            self.assertEqual(policy["command"], "allow")
            self.assertEqual(policy["commandAllowPrefixes"], ["git status"])
            self.assertEqual(policy["tasks"], {})
            self.assertEqual(policy["plugins"], {})

    def test_existing_policy_is_never_overwritten(self):
        self.store.apply_default_policy("inst", "demo", {"read": "allow"}, commands=False)
        changed = self.store.apply_default_policy(
            "inst", "demo", {"read": "deny", "write": "deny"}, commands=False
        )
        self.assertEqual(changed, 0)
        _, policy = self.policy("cid-a", "demo")
        self.assertEqual(policy["read"], "allow")

    def test_command_key_skipped_without_command_capability(self):
        self.store.apply_default_policy("inst", "plain", {"read": "ask", "command": "allow"}, commands=False)
        _, policy = self.policy("cid-a", "plain")
        self.assertNotIn("command", policy)
        self.assertNotIn("commandAllowPrefixes", policy)

    def test_unknown_modes_fall_back_to_deny_and_leave_no_row(self):
        applied = self.store.apply_default_policy(
            "inst", "odd", {"read": "always", "write": None}, commands=False
        )
        self.assertEqual(applied, 0)
        revision, policy = self.policy("cid-a", "odd")
        self.assertEqual(revision, 0)
        self.assertEqual(policy, {})


class NativeAddInheritanceTest(unittest.TestCase):
    def test_projects_add_applies_saved_default_policy_to_new_workspace(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        store = Store(directory / "control.sqlite3")
        store.sync_links("live", {"cid-1": "Gemini"})
        previous = desktop_auto.load_ui_settings(directory)
        desktop_auto.save_ui_settings(directory, {
            **previous,
            "defaultPolicy": {
                "read": "allow", "write": "ask", "command": "ask",
                "delete": "deny", "push": "deny", "power": "ask",
                "commandAllowPrefixes": [],
            },
        })
        catalog = {"projects": {}, "capabilities": {"command": True}, "workspaceEndpoint": {"port": 1, "key": "k"}}
        with (
            patch("gemini_bridge.native_host.health", return_value=("live", {"port": 1})),
            patch("gemini_bridge.native_host.Store", return_value=store),
            patch.object(store, "catalog", return_value=catalog),
            patch(
                "gemini_bridge.native_host.native_add",
                return_value={"id": "demo", "path": "C:/demo", "tasks": [], "isDefault": True},
            ),
        ):
            reply = dispatch({"v": 1, "op": "projects.add", "path": "C:/demo"}, directory)
        self.assertTrue(reply["ok"])
        with store.read_tx() as db:
            revision, policy = Store.policy(db, "cid-1", "demo")
        self.assertEqual(revision, 1)
        self.assertEqual(policy["read"], "allow")
        self.assertEqual(policy["write"], "ask")
        self.assertEqual(policy["command"], "ask")
        self.assertEqual(policy["delete"], "deny")

    def test_projects_add_existing_registration_keeps_old_policy(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        store = Store(directory / "control.sqlite3")
        store.sync_links("live", {"cid-1": "Gemini"})
        store.apply_default_policy("live", "demo", {"read": "ask"}, commands=False)
        desktop_auto.save_ui_settings(directory, {
            **desktop_auto.load_ui_settings(directory),
            "defaultPolicy": {"read": "allow"},
        })
        catalog = {"projects": {"demo": {"root": "C:/demo", "instructions": [], "tasks": {}}}, "capabilities": {}}
        with (
            patch("gemini_bridge.native_host.health", return_value=("live", {"port": 1})),
            patch("gemini_bridge.native_host.Store", return_value=store),
            patch.object(store, "catalog", return_value=catalog),
            patch(
                "gemini_bridge.native_host.native_add",
                return_value={"id": "demo", "path": "C:/demo", "tasks": [], "isDefault": True},
            ),
        ):
            reply = dispatch({"v": 1, "op": "projects.add", "path": "C:/demo"}, directory)
        self.assertTrue(reply["ok"])
        with store.read_tx() as db:
            _, policy = Store.policy(db, "cid-1", "demo")
        self.assertEqual(policy["read"], "ask")
