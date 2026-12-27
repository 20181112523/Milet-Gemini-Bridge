import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gemini_bridge import desktop_auto, desktop_sound


def _dashboard():
    return {
        "projects": [
            {"id": "p1", "tasks": ["t1", "t2"]},
            {"id": "p2", "tasks": []},
        ],
        "connections": [{"id": "c1"}, {"id": "c2"}],
        "plugins": [{"permissionKey": "plugin:web"}, {"permissionKey": "plugin:godot"}],
        "capabilities": {"command": True},
        "policies": [
            {
                "projectId": "p1",
                "revision": 3,
                "policy": {
                    "connectionId": "c1",
                    "read": "allow", "write": "ask", "delete": "ask",
                    "push": "ask", "power": "ask", "command": "ask",
                    "commandAllowPrefixes": ["npm"],
                    "tasks": {"t1": "ask", "t2": "ask"},
                    "plugins": {"plugin:web": "ask"},
                },
            },
        ],
    }


class _FakeDispatch:
    def __init__(self, dash, conflict_once=False):
        self.dash = dash
        self.conflict_once = conflict_once
        self.saved = {}
        self.decisions = []

    def __call__(self, request):
        op = request.get("op")
        if op == "dashboard.get":
            return {"v": 1, "ok": True, "data": self.dash}
        if op == "policy.save":
            key = (request["projectId"], request["policy"]["connectionId"], request["revision"])
            if self.conflict_once and key[2] == 3:
                self.conflict_once = False
                return {"v": 1, "ok": False, "code": "revision_conflict"}
            self.saved[(key[0], key[1])] = request["policy"]
            return {"v": 1, "ok": True, "data": {"revision": key[2] + 1, "policy": request["policy"]}}
        if op == "approvals.decide":
            self.decisions.append(request["id"])
            return {"v": 1, "ok": True, "data": {"id": request["id"]}}
        return {"v": 1, "ok": False, "code": "unknown"}


class DesktopAutoTests(unittest.TestCase):
    def test_ui_settings_roundtrip_and_clamp(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            self.assertEqual(desktop_auto.load_ui_settings(directory), desktop_auto.DEFAULT_UI_SETTINGS)
            saved = desktop_auto.save_ui_settings(directory, {
                "autoApproveAll": True, "soundVolume": 250, "theme": "dark", "extra": 1,
            })
            self.assertTrue(saved["autoApproveAll"])
            self.assertEqual(saved["soundVolume"], 100)
            self.assertEqual(saved["theme"], "dark")
            self.assertNotIn("extra", saved)
            self.assertEqual(desktop_auto.load_ui_settings(directory), saved)

    def test_targets_cover_all_projects_and_connections(self):
        targets = desktop_auto.build_policy_targets(_dashboard())
        combos = {(t["projectId"], t["connectionId"]) for t in targets}
        self.assertEqual(combos, {("p1", "c1"), ("p1", "c2"), ("p2", "c1"), ("p2", "c2")})
        p2_c2 = next(t for t in targets if t["projectId"] == "p2" and t["connectionId"] == "c2")
        self.assertEqual(p2_c2["revision"], 0)
        self.assertTrue(p2_c2["needsAllow"])
        policy = p2_c2["policy"]
        for key in desktop_auto.CORE_KEYS:
            self.assertEqual(policy[key], "allow")
        self.assertEqual(policy["command"], "allow")
        self.assertEqual(policy["plugins"], {"plugin:web": "allow", "plugin:godot": "allow"})
        self.assertEqual(policy["tasks"], {})
        p1_c1 = next(t for t in targets if t["projectId"] == "p1" and t["connectionId"] == "c1")
        self.assertEqual(p1_c1["revision"], 3)
        self.assertEqual(p1_c1["policy"]["tasks"], {"t1": "allow", "t2": "allow"})
        self.assertEqual(p1_c1["policy"]["commandAllowPrefixes"], ["npm"])
        self.assertTrue(p1_c1["needsAllow"])

    def test_apply_allows_every_target_and_retries_conflict(self):
        dispatch = _FakeDispatch(_dashboard(), conflict_once=True)
        result = desktop_auto.apply_auto_allow_all(dispatch)
        self.assertEqual(result["targets"], 4)
        self.assertEqual(result["updated"], 4)
        self.assertEqual(set(dispatch.saved), {("p1", "c1"), ("p1", "c2"), ("p2", "c1"), ("p2", "c2")})
        self.assertEqual(dispatch.saved[("p1", "c1")]["write"], "allow")
        self.assertEqual(dispatch.saved[("p1", "c1")]["command"], "allow")

    def test_apply_skips_targets_already_all_allow(self):
        dash = _dashboard()
        dash["projects"] = [{"id": "p1", "tasks": ["t1", "t2"]}]
        dash["connections"] = [{"id": "c1"}]
        dash["policies"][0]["policy"].update({
            "write": "allow", "delete": "allow", "push": "allow", "power": "allow",
            "command": "allow", "tasks": {"t1": "allow", "t2": "allow"},
            "plugins": {"plugin:web": "allow", "plugin:godot": "allow"},
        })
        dispatch = _FakeDispatch(dash)
        result = desktop_auto.apply_auto_allow_all(dispatch)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(dispatch.saved, {})

    def test_policy_needs_allow_without_command_capability(self):
        self.assertTrue(desktop_auto.policy_needs_allow({"revision": 0}, set(), has_command=False))
        done = {
            "revision": 2,
            "policy": {k: "allow" for k in desktop_auto.CORE_KEYS} | {"plugins": {"plugin:web": "allow"}},
        }
        self.assertFalse(desktop_auto.policy_needs_allow(done, {"plugin:web"}, has_command=False))
        self.assertTrue(desktop_auto.policy_needs_allow(done, {"plugin:web"}, has_command=True))

    def test_auto_approve_pending_only_pending_and_unexpired(self):
        with TemporaryDirectory() as name:
            directory = Path(name)
            conn = sqlite3.connect(directory / "control.sqlite3")
            conn.execute("CREATE TABLE approvals (id TEXT PRIMARY KEY, status TEXT, expires REAL)")
            now = time.time()
            conn.executemany(
                "INSERT INTO approvals VALUES (?,?,?)",
                [("a1", "pending", now + 60), ("a2", "approved", now + 60), ("a3", "pending", now - 1)],
            )
            conn.commit()
            conn.close()
            dispatch = _FakeDispatch(_dashboard())
            approved = desktop_auto.auto_approve_pending(directory, dispatch)
            self.assertEqual(approved, 1)
            self.assertEqual(dispatch.decisions, ["a1"])

    def test_chime_wav_respects_volume(self):
        loud = desktop_sound.build_chime_wav("normal", 90)
        quiet = desktop_sound.build_chime_wav("normal", 20)
        self.assertEqual(loud[:4], b"RIFF")
        self.assertEqual(len(loud), len(quiet))
        self.assertNotEqual(loud, quiet)
        self.assertEqual(desktop_sound.normalize_volume(-5), 0)
        self.assertEqual(desktop_sound.normalize_volume("bad"), 80)


if __name__ == "__main__":
    unittest.main()
