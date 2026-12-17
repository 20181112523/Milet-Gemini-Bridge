import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from gemini_bridge.control_store import Store
from gemini_bridge.island_activity import IslandActivity
from gemini_bridge.settings import write_json


class ActivityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "test #1"
        self.directory.mkdir()
        self.instance = "https://example.test"
        write_json(self.directory / "runtime.json", {"origin": self.instance})
        self.activity = IslandActivity(self.directory)
        self.path = self.directory / "control.sqlite3"

    def test_does_not_create_missing_store(self):
        self.assertIsNone(self.activity.sample(True))
        self.assertFalse(self.path.exists())

    def test_command_running_finished_expired_and_restart(self):
        store = Store(self.path)
        with store.tx() as db:
            call = store.start_tool_call(db, self.instance, "bridge", "run_command", "grep --token abc file")
            store.start_tool_call(db, "another", "outside", "read_image", "test.png")
        signal = self.activity.sample(True)
        self.assertEqual(signal["label"], "正在执行一条命令")
        self.assertEqual(signal["detail"], "run_command · grep")
        self.assertEqual(signal["project"], "bridge")
        self.assertNotIn("abc", str(signal))
        store.finish_tool_call(self.instance, call, "succeeded")
        self.assertEqual(self.activity.sample(True)["label"], "执行了一条命令")
        self.assertEqual(self.activity.sample(False)["label"], "Ran a command")
        with patch("gemini_bridge.island_activity.time.time", return_value=time.time() + 6):
            self.assertIsNone(self.activity.sample(True))
            self.assertIsNone(IslandActivity(self.directory).sample(True))

    def test_connection_and_call_identity_follow_current_instance(self):
        store = Store(self.path)
        store.sync_links("old", {"a": "Gemini"})
        self.assertIsNone(self.activity.sample(True))
        self.assertFalse(self.activity.connected)
        store.sync_links(self.instance, {"b": "Gemini"})
        self.assertIsNone(self.activity.sample(True))
        self.assertTrue(self.activity.connected)
        with store.tx() as db:
            call = store.start_tool_call(db, self.instance, "p", "read_image", "example.png")
        self.assertEqual(self.activity.sample(True)["id"], call)
        store.finish_tool_call(self.instance, call, "succeeded")
        self.assertEqual(self.activity.sample(True)["id"], call)
        store.sync_links(self.instance, {})
        self.activity.sample(True)
        self.assertFalse(self.activity.connected)

    def test_source_uses_connection_and_path_and_duration_survives_restart(self):
        store = Store(self.path)
        store.sync_links(self.instance, {"a": "Gemini A", "b": "Gemini B"})
        for number, cid in enumerate(("a", "b"), 1):
            store.chat_ticket(self.instance, cid, "/agent")
            store.set_session_name(self.instance, number, "Chat " + cid)
        start = time.time() - 2
        with patch("gemini_bridge.control_store.time.time", return_value=start), store.tx() as db:
            call = store.start_tool_call(db, self.instance, "project", "read_file", "a.txt",
                                         cid="b", chat_path="/agent")
        self.assertEqual(self.activity.sample(True)["source"], "Chat b")
        with patch("gemini_bridge.control_store.time.time", return_value=start + 1.5):
            store.finish_tool_call(self.instance, call, "succeeded")
        finished = IslandActivity(self.directory).sample(True)
        self.assertEqual(finished["duration"], 1.5)
        self.assertEqual(finished["source"], "Chat b")

    def test_short_calls_and_failures(self):
        store = Store(self.path)
        for action, label in (("apply_patch", "修改了一个文件"), ("read_image", "查看了一张图像")):
            with store.tx() as db:
                call = store.start_tool_call(db, self.instance, "bridge", action, "private/path/file.png")
            store.finish_tool_call(self.instance, call, "succeeded")
            signal = self.activity.sample(True)
            self.assertEqual(signal["label"], label)
            self.assertEqual(signal["detail"], action + " · file.png")
        with store.tx() as db:
            call = store.start_tool_call(db, self.instance, "bridge", "search_files", "topsecret")
        store.finish_tool_call(self.instance, call, "interrupted")
        signal = self.activity.sample(True)
        self.assertEqual(signal["status"], "failed")
        self.assertNotIn("topsecret", str(signal))
        self.assertNotIn("搜索了", signal["label"])

    def test_pending_takes_precedence_without_exposing_arguments(self):
        pending = {
            "action": "run_command",
            "command": "curl https://localhost/path?key=xy",
            "projectId": "work",
        }
        signal = self.activity.sample(True, pending)
        self.assertEqual(signal["status"], "pending")
        self.assertIn("待审批", signal["label"])
        self.assertNotIn("curl", signal["label"])
        self.assertNotIn("localhost", str(signal))
        self.assertEqual(self.activity.sample(True, {"action": "plugin_secret"})["detail"], "")
