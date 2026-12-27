"""Auto-memory archiving of settled tool activity and its desktop bridge."""

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from gemini_bridge import desktop_auto, desktop_context, desktop_updater, memory_store
from gemini_bridge.desktop_ui import DesktopBridgeApi


class AutoMemoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.mem_dir = self.root / "mem"
        self.ckpt_dir = self.root / "ckpt"
        memory_store.set_memory_dirs(
            self.state, memory_dir=str(self.mem_dir), checkpoint_dir=str(self.ckpt_dir)
        )
        conn = sqlite3.connect(self.state / "control.sqlite3")
        conn.execute(
            "CREATE TABLE activity(seq INTEGER PRIMARY KEY AUTOINCREMENT, aid TEXT, cid TEXT, project TEXT,"
            " action TEXT, status TEXT, created REAL, summary TEXT, log TEXT)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def _add_activity(self, action, status="success", summary="", log=""):
        conn = sqlite3.connect(self.state / "control.sqlite3")
        try:
            cur = conn.execute(
                "INSERT INTO activity(aid,cid,project,action,status,created,summary,log) VALUES (?,?,?,?,?,?,?,?)",
                ("a", "c1", "proj", action, status, time.time(), summary, log),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    def _enable(self, enabled=True):
        settings = desktop_auto.load_ui_settings(self.state)
        desktop_auto.save_ui_settings(self.state, {**settings, "autoMemory": enabled})

    def test_defaults_and_sanitize(self):
        defaults = desktop_auto.load_ui_settings(self.state)
        self.assertFalse(defaults["autoMemory"])
        self.assertEqual(defaults["autoMemorySeq"], 0)
        cleaned = desktop_auto.sanitize_ui_settings({"autoMemory": True, "autoMemorySeq": "7"})
        self.assertTrue(cleaned["autoMemory"])
        self.assertEqual(cleaned["autoMemorySeq"], 7)
        cleaned = desktop_auto.sanitize_ui_settings({"autoMemory": "yes", "autoMemorySeq": -5})
        self.assertFalse(cleaned["autoMemory"])
        self.assertEqual(cleaned["autoMemorySeq"], 0)

    def test_disabled_step_is_noop(self):
        self._add_activity("read_file", summary="read main.py")
        result = desktop_context.auto_memory_step(self.state)
        self.assertFalse(result["enabled"])
        self.assertEqual(result["captured"], 0)
        self.assertEqual(memory_store.list_memories(self.mem_dir), [])

    def test_enable_initializes_seq_without_backfill(self):
        self._add_activity("read_file", summary="old one")
        self._add_activity("write_file", summary="old two")
        self._enable(True)
        result = desktop_context.auto_memory_step(self.state)
        self.assertTrue(result["initialized"])
        self.assertEqual(result["captured"], 0)
        self.assertEqual(desktop_auto.load_ui_settings(self.state)["autoMemorySeq"], 2)
        self.assertEqual(memory_store.list_memories(self.mem_dir), [])

    def test_increment_capture_creates_memory(self):
        self._add_activity("read_file", summary="历史活动")
        self._enable(True)
        desktop_context.auto_memory_step(self.state)
        self._add_activity("write_file", summary="修改 C:\\proj\\alpha\\main.py 完成")
        self._add_activity("run_command", summary="pytest -q 全部通过")
        result = desktop_context.auto_memory_step(self.state)
        self.assertEqual(result["captured"], 2)
        self.assertEqual(result["seq"], 3)
        records = memory_store.list_memories(self.mem_dir)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertIn(memory_store.AUTO_MEMORY_TAG, rec.tags)
        self.assertEqual(rec.kind, "fact")
        self.assertTrue(rec.title.startswith("自动记录 "))
        self.assertIn("write_file", rec.content)
        self.assertIn("pytest -q 全部通过", rec.content)
        self.assertIn("C:\\proj\\alpha\\main.py", rec.refs)
        self.assertEqual(desktop_auto.load_ui_settings(self.state)["autoMemorySeq"], 3)

        again = desktop_context.auto_memory_step(self.state)
        self.assertEqual(again["captured"], 0)
        self.assertEqual(len(memory_store.list_memories(self.mem_dir)), 1)

    def test_running_rows_wait_for_settle(self):
        self._add_activity("read_file", summary="历史活动")
        self._enable(True)
        desktop_context.auto_memory_step(self.state)
        baseline = desktop_auto.load_ui_settings(self.state)["autoMemorySeq"]
        self.assertEqual(baseline, 1)
        seq = self._add_activity("run_command", status="running", summary="long job")
        result = desktop_context.auto_memory_step(self.state)
        self.assertEqual(result["captured"], 0)
        self.assertEqual(desktop_auto.load_ui_settings(self.state)["autoMemorySeq"], baseline)
        conn = sqlite3.connect(self.state / "control.sqlite3")
        conn.execute("UPDATE activity SET status='success' WHERE seq=?", (seq,))
        conn.commit()
        conn.close()
        settled = desktop_context.auto_memory_step(self.state)
        self.assertEqual(settled["captured"], 1)
        self.assertEqual(settled["seq"], seq)
        self.assertEqual(len(memory_store.list_memories(self.mem_dir)), 1)

    def test_bridge_stats_and_toggle(self):
        self._add_activity("read_file", summary="查看 C:\\proj\\alpha\\readme.md")
        api = DesktopBridgeApi(self.state)
        stats = api.memory_stats()
        self.assertFalse(stats["autoMemory"])
        self.assertEqual(stats["memoryCount"], 0)

        enabled = api.set_auto_memory(True)
        self.assertTrue(enabled["enabled"])
        self.assertTrue(enabled["autoMemory"])
        self.assertEqual(desktop_auto.load_ui_settings(self.state)["autoMemorySeq"], 1)

        self._add_activity("write_file", summary="修改 C:\\proj\\alpha\\main.py")
        step = desktop_context.auto_memory_step(self.state)
        self.assertEqual(step["captured"], 1)
        stats = api.memory_stats()
        self.assertEqual(stats["memoryCount"], 1)
        self.assertEqual(stats["autoCount"], 1)
        self.assertGreaterEqual(stats["trackedFiles"], 1)

        disabled = api.set_auto_memory(False)
        self.assertFalse(disabled["enabled"])
        self.assertFalse(disabled["autoMemory"])

    def test_update_badge_respects_auto_check(self):
        api = DesktopBridgeApi(self.state)
        badge = api.update_badge()
        self.assertFalse(badge["enabled"])
        self.assertFalse(badge["hasUpdate"])

        settings = desktop_auto.load_ui_settings(self.state)
        desktop_auto.save_ui_settings(self.state, {**settings, "updateAutoCheck": True})
        fake = {
            "hasUpdate": True,
            "latestVersion": "9.9.9",
            "tagName": "v9.9.9",
            "downloadUrl": "https://github.com/20181112523/Milet-Gemini-Bridge/releases/download/v9.9.9/a.zip",
        }
        with mock.patch.object(desktop_updater, "check_update", return_value=fake):
            badge = api.update_badge()
        self.assertTrue(badge["enabled"])
        self.assertTrue(badge["hasUpdate"])
        self.assertEqual(badge["latestVersion"], "9.9.9")
        self.assertEqual(badge["latestTag"], "v9.9.9")


if __name__ == "__main__":
    unittest.main()
