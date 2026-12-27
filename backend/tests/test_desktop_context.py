"""Context watermark estimate and /compact checkpoint creation."""

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from gemini_bridge import desktop_context, memory_store


class DesktopContextTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _seed_activity(self):
        conn = sqlite3.connect(self.state / "control.sqlite3")
        conn.execute(
            "CREATE TABLE activity(seq INTEGER PRIMARY KEY AUTOINCREMENT, aid TEXT, cid TEXT, project TEXT,"
            " action TEXT, status TEXT, created REAL, summary TEXT, log TEXT)"
        )
        for idx in range(3):
            conn.execute(
                "INSERT INTO activity(aid,cid,project,action,status,created,summary,log) VALUES (?,?,?,?,?,?,?,?)",
                (f"a{idx}", "c1", "proj", "run_command", "success", time.time(),
                 f"执行命令 {idx} " + "x" * 40, "y" * 200),
            )
        conn.commit()
        conn.close()

    def test_metrics_estimate_and_levels(self):
        items = [
            {"id": 5, "action": "read_file", "summary": "a" * 400, "log": ""},
            {"id": 6, "action": "run_command", "summary": "b" * 400, "log": "c" * 800},
        ]
        metrics = desktop_context.compute_context_metrics(items, limit_tokens=128000)
        self.assertEqual(metrics["toolCalls"], 2)
        expected = (desktop_context.estimate_tokens("read_file " + "a" * 400)
                    + desktop_context.estimate_tokens("run_command " + "b" * 400 + " " + "c" * 800))
        self.assertEqual(metrics["toolTokens"], expected)
        self.assertEqual(metrics["totalTokens"], 12000 + expected)
        self.assertEqual(metrics["level"], "ok")
        self.assertEqual(metrics["maxSeq"], 6)

        warn = desktop_context.compute_context_metrics(items, limit_tokens=128000, base_tokens=76800)
        self.assertEqual(warn["level"], "warn")
        high = desktop_context.compute_context_metrics(items, limit_tokens=128000, base_tokens=109000)
        self.assertEqual(high["level"], "high")

    def test_baseline_excludes_earlier_activity(self):
        items = [
            {"id": 1, "action": "x", "summary": "a" * 4000, "log": ""},
            {"id": 2, "action": "x", "summary": "a" * 4000, "log": ""},
            {"id": 3, "action": "x", "summary": "a" * 40, "log": ""},
        ]
        metrics = desktop_context.compute_context_metrics(items, baseline_seq=2)
        self.assertEqual(metrics["toolCalls"], 1)
        self.assertEqual(metrics["toolTokens"], desktop_context.estimate_tokens("x " + "a" * 40))
        self.assertEqual(metrics["baselineSeq"], 2)

    def test_normalize_limit_and_settings_persist(self):
        self.assertEqual(desktop_context.normalize_limit(128000), 128000)
        self.assertEqual(desktop_context.normalize_limit(1000000), 1000000)
        self.assertEqual(desktop_context.normalize_limit("oops"), 256000)
        self.assertEqual(desktop_context.normalize_limit(512000), 256000)

        result = desktop_context.set_context_limit(self.state, 128000)
        self.assertEqual(result["limitTokens"], 128000)
        self.assertEqual(desktop_context.context_metrics(self.state)["limitTokens"], 128000)

    def test_context_metrics_and_reset_from_activity_db(self):
        self._seed_activity()
        metrics = desktop_context.context_metrics(self.state)
        self.assertEqual(metrics["toolCalls"], 3)
        self.assertGreater(metrics["toolTokens"], 0)
        self.assertEqual(metrics["maxSeq"], 3)

        reset = desktop_context.reset_context_baseline(self.state)
        self.assertTrue(reset["reset"])
        self.assertEqual(reset["baselineSeq"], 3)
        self.assertEqual(reset["toolCalls"], 0)
        self.assertEqual(reset["totalTokens"], desktop_context.BASE_TOKENS)

    def test_create_checkpoint_snapshots_activity(self):
        self._seed_activity()
        (self.state / "projects.json").write_text(
            '{"default": "p1", "projects": {"p1": {"path": "C:/proj/alpha"}}}', encoding="utf-8"
        )
        with_context = memory_store.set_memory_dirs
        custom = self.root / "mem"
        custom_ckpt = self.root / "ckpt"
        # Redirect both dirs through prefs so the test stays inside the temp folder.
        with_context(self.state, memory_dir=str(custom), checkpoint_dir=str(custom_ckpt))
        result = desktop_context.create_checkpoint(self.state, title="发版前快照")
        checkpoint = result["checkpoint"]
        self.assertEqual(checkpoint["title"], "发版前快照")
        self.assertEqual(checkpoint["workspace"], "C:/proj/alpha")
        stored = memory_store.list_checkpoints(custom_ckpt)
        self.assertEqual(len(stored), 1)
        body = memory_store.read_checkpoint_body(stored[0], max_chars=5000)
        self.assertIn("C:/proj/alpha", body)
        self.assertIn("run_command", body)
        self.assertIn("最近活动：3 条", body)
        self.assertIn("发版前快照", result["resumePrompt"])

    def test_compact_prompt_mentions_connector(self):
        prompt = desktop_context.build_compact_prompt("Gemini Bridge")
        self.assertTrue(prompt.startswith("@Gemini Bridge "))
        self.assertIn("交接摘要", prompt)


if __name__ == "__main__":
    unittest.main()
