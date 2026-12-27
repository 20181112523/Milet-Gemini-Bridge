"""Memory library & checkpoint store: persistence, search, prompts and native ops."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gemini_bridge import memory_store, native_host


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.mem_dir = self.root / "mem"
        self.ckpt_dir = self.root / "ckpt"
        self.state = self.root / "state"
        self.state.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_memory_dirs_default_and_custom_override(self):
        with patch.object(Path, "home", return_value=self.root):
            mem, ckpt = memory_store.memory_dirs()
        self.assertEqual(mem, self.root / ".gemini" / "bridge_memory")
        self.assertEqual(ckpt, self.root / ".gemini" / "bridge_checkpoints")

        custom_mem = self.root / "custom_mem"
        custom_ckpt = self.root / "custom_ckpt"
        res = memory_store.set_memory_dirs(
            self.state, memory_dir=str(custom_mem), checkpoint_dir=str(custom_ckpt)
        )
        self.assertEqual(res["memoryDir"], str(custom_mem))
        mem, ckpt = memory_store.memory_dirs(self.state)
        self.assertEqual((mem, ckpt), (custom_mem, custom_ckpt))
        cleared = memory_store.set_memory_dirs(self.state, memory_dir="", checkpoint_dir="")
        with patch.object(Path, "home", return_value=self.root):
            mem, ckpt = memory_store.memory_dirs(self.state)
        self.assertEqual(mem, self.root / ".gemini" / "bridge_memory")
        self.assertEqual(ckpt, self.root / ".gemini" / "bridge_checkpoints")
        self.assertIn("memoryDir", cleared)

    def test_memory_crud_search_projects_and_reopen(self):
        saved = memory_store.save_memory_record(
            self.mem_dir, title="部署约定", content="必须用 venv 里的 python 运行单测",
            kind="pin", project_display="C:\\proj\\alpha", tags="部署, 规范", refs=["docs/deploy.md"],
        )
        memory_store.save_memory_record(
            self.mem_dir, title="避免删目录", content="删除前先备份 .git",
            kind="pitfall", project_display="C:\\proj\\beta",
        )
        self.assertTrue(saved.id.startswith("mem_"))

        all_records = memory_store.list_memories(self.mem_dir)
        self.assertEqual(len(all_records), 2)
        # Higher importance (pin) sorts first.
        self.assertEqual(all_records[0].title, "部署约定")
        self.assertEqual(all_records[0].tags, ["部署", "规范"])
        self.assertEqual(all_records[0].refs, ["docs/deploy.md"])
        self.assertTrue(all_records[0].updated_text)

        self.assertEqual([r.title for r in memory_store.list_memories(self.mem_dir, query="venv")], ["部署约定"])
        self.assertEqual([r.title for r in memory_store.list_memories(self.mem_dir, kind="pitfall")], ["避免删目录"])
        beta = memory_store.list_memories(self.mem_dir, project="C:\\proj\\beta")
        self.assertEqual([r.title for r in beta], ["避免删目录"])
        projects = dict(memory_store.list_memory_projects(self.mem_dir))
        self.assertEqual(projects["C:\\proj\\alpha"], 1)
        self.assertEqual(projects["C:\\proj\\beta"], 1)

        # Update in place keeps id and created_at.
        updated = memory_store.save_memory_record(
            self.mem_dir, title="部署约定 v2", content="改用 uv run pytest", kind="pin",
            project_display="C:\\proj\\alpha", memory_id=saved.id,
        )
        self.assertEqual(updated.id, saved.id)
        self.assertAlmostEqual(updated.created_at, saved.created_at, places=3)
        self.assertEqual(memory_store.get_memory(self.mem_dir, saved.id).title, "部署约定 v2")

        # Reopen from disk proves persistence.
        self.assertEqual(len(memory_store.list_memories(self.mem_dir)), 2)
        self.assertTrue(memory_store.delete_memory_record(self.mem_dir, saved.id))
        self.assertFalse(memory_store.delete_memory_record(self.mem_dir, saved.id))
        self.assertEqual(len(memory_store.list_memories(self.mem_dir)), 1)

    def test_save_memory_validation(self):
        with self.assertRaises(ValueError):
            memory_store.save_memory_record(self.mem_dir, title="", content="x")
        with self.assertRaises(ValueError):
            memory_store.save_memory_record(self.mem_dir, title="t", content="  ")

    def test_checkpoint_save_list_read_delete_and_persistence(self):
        first = memory_store.save_checkpoint(
            self.ckpt_dir, title="交接 A", body="# 交接\n- 已完成 X\n- 待办 Y", workspace="C:\\proj\\alpha",
        )
        second = memory_store.save_checkpoint(self.ckpt_dir, title="交接 B", body="# 交接 B", auto=True)
        listed = memory_store.list_checkpoints(self.ckpt_dir)
        self.assertEqual([c.id for c in listed], [second.id, first.id])
        self.assertEqual(listed[0].title, "交接 B")
        self.assertTrue(listed[0].auto)
        self.assertTrue(Path(first.path).is_file())
        self.assertIn("已完成 X", memory_store.read_checkpoint_body(first))
        self.assertEqual(len(memory_store.list_checkpoints(self.ckpt_dir, query="已完成")), 1)

        self.assertTrue(memory_store.delete_checkpoint_record(self.ckpt_dir, first.id))
        self.assertFalse(Path(first.path).exists())
        self.assertEqual([c.id for c in memory_store.list_checkpoints(self.ckpt_dir)], [second.id])
        self.assertFalse(memory_store.delete_checkpoint_record(self.ckpt_dir, "missing"))

    def test_injection_prompts(self):
        rec = memory_store.save_memory_record(
            self.mem_dir, title="规则一", content="所有测试必须离线可跑", kind="pin", project_display="alpha",
            refs=["tests/a.py"],
        )
        prompt = memory_store.build_memories_injection_prompt("Gemini Bridge", [rec])
        self.assertTrue(prompt.startswith("@Gemini Bridge "))
        self.assertIn("规则一", prompt)
        self.assertIn("所有测试必须离线可跑", prompt)
        self.assertIn("tests/a.py", prompt)
        self.assertIn("alpha", prompt)
        empty = memory_store.build_memories_injection_prompt("自定义", [])
        self.assertTrue(empty.startswith("@自定义 "))

        ckpt = memory_store.save_checkpoint(self.ckpt_dir, title="快照 1", body="正文内容" * 20, workspace="W")
        resume = memory_store.build_checkpoint_injection_prompt("Gemini Bridge", ckpt)
        self.assertIn("快照 1", resume)
        self.assertIn("正文内容", resume)
        self.assertIn("W", resume)

    def test_native_ops_use_the_shared_library(self):
        with patch.object(memory_store.Path, "home", return_value=self.root):
            saved = native_host.dispatch({
                "v": 1, "op": "memory.save",
                "record": {"title": "网页端记忆", "content": "来自原生消息通道", "kind": "fact", "projectDisplay": "web"},
            }, directory=self.state)
            self.assertTrue(saved["ok"], saved)
            listed = native_host.dispatch(
                {"v": 1, "op": "memory.list", "query": "原生消息"}, directory=self.state
            )
            self.assertEqual([i["title"] for i in listed["data"]["items"]], ["网页端记忆"])
            created = native_host.dispatch(
                {"v": 1, "op": "checkpoint.create", "title": "原生快照"}, directory=self.state
            )
            self.assertTrue(created["ok"], created)
            self.assertEqual(created["data"]["checkpoint"]["title"], "原生快照")
            ckpts = native_host.dispatch(
                {"v": 1, "op": "checkpoint.list", "query": "原生快照"}, directory=self.state
            )
            self.assertEqual(len(ckpts["data"]["items"]), 1)
            deleted = native_host.dispatch(
                {"v": 1, "op": "memory.delete", "memoryId": saved["data"]["record"]["id"]}, directory=self.state
            )
            self.assertTrue(deleted["data"]["deleted"])
        self.assertTrue((self.root / ".gemini" / "bridge_memory" / "memory.sqlite3").exists())

    def test_memory_store_does_not_touch_control_database(self):
        control = self.state / "control.sqlite3"
        conn = sqlite3.connect(control)
        conn.execute("CREATE TABLE approvals(id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO approvals VALUES ('a1', 'pending')")
        conn.commit()
        conn.close()
        before = control.read_bytes()
        with patch.object(memory_store.Path, "home", return_value=self.root):
            memory_store.save_memory_record(self.mem_dir, title="t", content="c")
            memory_store.save_checkpoint(self.ckpt_dir, title="k", body="b")
            memory_store.list_memories(self.mem_dir)
        self.assertEqual(control.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
