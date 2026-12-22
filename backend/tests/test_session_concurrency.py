"""Unit tests for same-session concurrent mutation guard (Issue #61)."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from gemini_bridge.command_runtime import register_commands
from gemini_bridge.connection_diagnostics import ConnectionTrace
from gemini_bridge.control_store import KEYS
from gemini_bridge.files import add_file_tools
from gemini_bridge.i18n import save_ui_lang_pref, t
from gemini_bridge.permission_engine import Permissions, ProtectedMCP
from gemini_bridge.permission_scope import Scope
from gemini_bridge.plugins import PluginContext
from gemini_bridge.project_edit import add_edit_tools
from gemini_bridge.project_registry import Projects
from gemini_bridge.project_trash import add_trash
from gemini_bridge.project_tree import add_search


class _OwnerAuthStub:
    issuer = "https://concurrency.example.invalid"

    def __init__(self, links=None):
        self._links = dict(links or {"link-1": "Gemini · 11111111"})

    def connections(self):
        return dict(self._links)

    def create_upload_ticket(self, *args, **kwargs):
        return "upload-ticket"

    def create_download_ticket(self, *args, **kwargs):
        return "download-ticket"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SessionConcurrencyGuardTests(unittest.IsolatedAsyncioTestCase):
    cid = "link-1"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        if os.name == "nt":
            for sub in ("_home", "_local", "_roaming"):
                (root / sub).mkdir(exist_ok=True)
            self.enterContext(patch.object(Path, "home", return_value=root / "_home"))
            self.enterContext(patch.dict(os.environ, {
                "LOCALAPPDATA": str(root / "_local"),
                "APPDATA": str(root / "_roaming"),
            }))

        self.root = root
        self.state = root / "state"
        self.project = root / "demo"
        self.state.mkdir()
        self.project.mkdir()
        save_ui_lang_pref(self.state, "zh-CN")

        (self.project / "readme.txt").write_bytes(b"initial content\n")
        (self.project / "patch_target.txt").write_bytes(b"line1\nline2\n")
        (self.project / "delete_me.txt").write_bytes(b"trash target\n")

        config = self.state / "projects.json"
        config.write_text(
            json.dumps({
                "default": "demo",
                "projects": {"demo": {"root": str(self.project), "tasks": {}, "instructions": []}},
            }),
            encoding="utf-8",
        )

        self.projects = Projects(config, root, self.state)
        self.auth = _OwnerAuthStub()
        self.mcp = ProtectedMCP("Concurrency fixture")
        add_file_tools(
            self.mcp,
            root,
            self.state,
            self.auth.issuer,
            self.auth.create_upload_ticket,
            self.auth.create_download_ticket,
            projects=self.projects,
        )
        add_edit_tools(self.mcp, self.projects)
        add_search(self.mcp, self.projects)
        add_trash(self.mcp, self.projects)
        self.plugins = PluginContext(self.mcp, self.projects, self.state, self.auth)
        register_commands(self.plugins)
        self.plugins.capabilities["command"] = True

        self.engine = Permissions(
            self.mcp,
            self.projects,
            self.auth,
            self.state / "control.sqlite3",
            self.plugins,
            approval_wait=0.0,
        )
        self.trace = ConnectionTrace()
        self.engine.connection_trace = self.trace
        self.revision = 0

        self.token_a = self.engine.store.chat_ticket(self.auth.issuer, self.cid, "/app/session-a")["sessionToken"]
        self.token_b = self.engine.store.chat_ticket(self.auth.issuer, self.cid, "/app/session-b")["sessionToken"]

    def set_policy(self, *, read="allow", write="allow", delete="allow", command="allow", push="deny", power="deny"):
        policy = dict.fromkeys(KEYS, "deny")
        policy.update(
            connectionId=self.cid,
            read=read,
            write=write,
            delete=delete,
            command=command,
            commandAllowPrefixes=[],
            push=push,
            power=power,
            tasks={},
            plugins={},
        )
        self.engine.store.save(
            "demo",
            policy,
            self.revision,
            self.projects.config["projects"],
            set(),
            commands=True,
        )
        self.revision += 1

    async def call_tool(self, name: str, **arguments):
        res = await self.engine.call(self.cid, name, arguments)
        if isinstance(res, dict):
            return res
        return res.structuredContent or json.loads(res.content[0].text)

    def test_mutating_capability_classification(self):
        self.assertFalse(Permissions._is_mutating_call(Scope("demo", ("read",), [], ""), "read_file"))
        self.assertFalse(Permissions._is_mutating_call(Scope("demo", ("screen",), [], ""), "capture"))
        self.assertFalse(Permissions._is_mutating_call(Scope("demo", ("read", "screen"), [], ""), "inspect"))
        self.assertFalse(Permissions._is_mutating_call(Scope("demo", (), [], ""), "command_status"))
        self.assertFalse(Permissions._is_mutating_call(Scope("demo", ("task:build",), [], ""), "task_status"))
        self.assertFalse(Permissions._is_mutating_call(Scope("demo", ("power",), [], ""), "power_status"))

        for perm, tool_name in (
            (("write",), "write_file"),
            (("read", "write"), "apply_patch"),
            (("delete",), "delete_file"),
            (("command",), "run_command"),
            (("push",), "git_exec"),
            (("power",), "shutdown_pc"),
            (("task:build",), "run_task"),
            (("plugin:custom",), "custom_mutate"),
        ):
            with self.subTest(perm=perm, tool=tool_name):
                self.assertTrue(Permissions._is_mutating_call(Scope("demo", perm, [], ""), tool_name))

    async def test_overlapping_mutating_calls_same_session_escalate_second_to_approval(self):
        self.set_policy(read="allow", write="allow", command="allow")

        entered = asyncio.Event()
        release = asyncio.Event()
        orig_execute = self.engine.execute

        async def gated_execute(cid, name, args, scope, revision, signature=(), approval_id=None, session=None):
            if name == "write_file" and args.get("path") == "first.txt":
                entered.set()
                await release.wait()
            return await orig_execute(cid, name, args, scope, revision, signature, approval_id, session)

        with patch.object(self.engine, "execute", side_effect=gated_execute):
            task1 = asyncio.create_task(
                self.call_tool("write_file", path="first.txt", content="from-1", overwrite=True, session_id=self.token_a)
            )
            await asyncio.wait_for(entered.wait(), timeout=2)

            # Second overlapping write_file on the SAME session is escalated to pending approval.
            res2 = await self.call_tool(
                "write_file", path="second.txt", content="from-2", overwrite=True, session_id=self.token_a
            )
            # Third overlapping apply_patch on the SAME session is also escalated to pending approval.
            res3 = await self.call_tool(
                "apply_patch",
                path="patch_target.txt",
                expected_sha256=_sha256("line1\nline2\n"),
                edits=[{"old_text": "line1", "new_text": "line1-edited"}],
                dry_run=False,
                session_id=self.token_a,
            )
            # Fourth overlapping run_command on the SAME session is also escalated to pending approval.
            res4 = await self.call_tool(
                "run_command",
                command="echo hello",
                session_id=self.token_a,
            )

            release.set()
            res1 = await task1

        self.assertNotEqual(res1.get("status"), "pending")
        self.assertEqual((self.project / "first.txt").read_text(encoding="utf-8"), "from-1")
        self.assertFalse((self.project / "second.txt").exists())
        self.assertEqual((self.project / "patch_target.txt").read_text(encoding="utf-8"), "line1\nline2\n")

        zh_warning = t("permission.concurrent_mutation_warning", lang="zh-CN")
        for res in (res2, res3, res4):
            self.assertEqual(res["status"], "pending")
            self.assertEqual(res.get("reason"), zh_warning)

        approvals = {item["id"]: item for item in self.engine.store.approvals()["items"]}
        for res in (res2, res3, res4):
            card = approvals[res["id"]]
            self.assertIn(zh_warning, card["impact"])
            self.assertEqual(card["allowOptions"], [])

        # Structured diagnostics and ConnectionTrace record the overlap without leaking secrets/tokens.
        diag = self.engine.concurrency_diagnostics()
        self.assertGreaterEqual(len(diag), 3)
        self.assertEqual(diag[-1]["tool"], "write_file")
        self.assertIn("write_file", diag[-1]["active_tools"])
        self.assertTrue(diag[-1]["escalated"])
        self.assertIsInstance(diag[-1]["timestamp"], float)
        trace_lines = self.trace.snapshot()
        self.assertTrue(any("CONCURRENCY" in line for line in trace_lines))
        self.assertNotIn(self.token_a, json.dumps(diag))
        self.assertNotIn(self.token_a, "\n".join(trace_lines))

        # Owner approves res2 (different target file) -> executes cleanly even though policy was "allow".
        aid2 = res2["id"]
        self.engine.store.decide(aid2, "allow_once", instance=self.auth.issuer)
        with self.engine.store.read_tx() as db:
            row2 = db.execute("SELECT * FROM approvals WHERE id=?", (aid2,)).fetchone()
        await self.engine.run_approved(row2)
        status2 = await self.call_tool("approval_status", id=aid2, session_id=self.token_a)
        self.assertEqual(status2["status"], "succeeded")
        self.assertEqual((self.project / "second.txt").read_text(encoding="utf-8"), "from-2")

        # Cancel remaining approvals and confirm in-flight tracker is completely empty.
        self.engine.store.decide(res3["id"], "cancel", instance=self.auth.issuer)
        self.engine.store.decide(res4["id"], "cancel", instance=self.auth.issuer)
        self.assertEqual(self.engine._inflight_mutations, {})

    async def test_escalated_same_file_overwrite_becomes_stale_after_first_write_changes_file(self):
        self.set_policy(read="allow", write="allow")
        save_ui_lang_pref(self.state, "en")

        entered = asyncio.Event()
        release = asyncio.Event()
        orig_execute = self.engine.execute

        async def gated_execute(cid, name, args, scope, revision, signature=(), approval_id=None, session=None):
            if args.get("content") == "v1":
                entered.set()
                await release.wait()
            return await orig_execute(cid, name, args, scope, revision, signature, approval_id, session)

        with patch.object(self.engine, "execute", side_effect=gated_execute):
            task1 = asyncio.create_task(
                self.call_tool("write_file", path="readme.txt", content="v1", overwrite=True, session_id=self.token_a)
            )
            await asyncio.wait_for(entered.wait(), timeout=2)

            res2 = await self.call_tool(
                "write_file", path="readme.txt", content="shadow-v2", overwrite=True, session_id=self.token_a
            )
            release.set()
            await task1

        en_warning = t("permission.concurrent_mutation_warning", lang="en")
        self.assertEqual(res2["status"], "pending")
        self.assertEqual(res2.get("reason"), en_warning)
        card = self.engine.store.approvals()["items"][0]
        self.assertIn(en_warning, card["impact"])

        # Approving the stale shadow write detects the file stamp mismatch and refuses to overwrite v1.
        aid = res2["id"]
        self.engine.store.decide(aid, "allow_once", instance=self.auth.issuer)
        with self.engine.store.read_tx() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
        await self.engine.run_approved(row)
        status = await self.call_tool("approval_status", id=aid, session_id=self.token_a)
        self.assertEqual(status["status"], "stale")
        self.assertEqual((self.project / "readme.txt").read_text(encoding="utf-8"), "v1")

    async def test_pending_mutating_approval_forces_subsequent_allow_mutation_to_pending(self):
        # delete requires approval, write is auto-allow
        self.set_policy(read="allow", write="allow", delete="ask")

        first = await self.call_tool("delete_file", path="delete_me.txt", mode="trash", session_id=self.token_a)
        self.assertEqual(first["status"], "pending")
        self.assertNotIn("reason", first)

        # While first mutating approval is still pending, an auto-allowed write_file on the SAME session is escalated!
        second = await self.call_tool(
            "write_file", path="blocked_while_pending.txt", content="nope", overwrite=True, session_id=self.token_a
        )
        self.assertEqual(second["status"], "pending")
        self.assertEqual(second.get("reason"), t("permission.concurrent_mutation_warning", lang="zh-CN"))
        self.assertFalse((self.project / "blocked_while_pending.txt").exists())

        # Different session is unaffected by token_a's pending approval.
        other_sess = await self.call_tool(
            "write_file", path="other_session.txt", content="ok", overwrite=True, session_id=self.token_b
        )
        self.assertNotEqual(other_sess.get("status"), "pending")
        self.assertEqual((self.project / "other_session.txt").read_text(encoding="utf-8"), "ok")

        # Once pending approvals for token_a are cleared (expired or cancelled), normal auto-allow resumes.
        self.engine.store.decide(second["id"], "cancel", instance=self.auth.issuer)
        with self.engine.store.tx() as db:
            db.execute("UPDATE approvals SET expires=? WHERE id=?", (time.time() - 5, first["id"]))

        third = await self.call_tool(
            "write_file", path="after_expired.txt", content="yes", overwrite=True, session_id=self.token_a
        )
        self.assertNotEqual(third.get("status"), "pending")
        self.assertEqual((self.project / "after_expired.txt").read_text(encoding="utf-8"), "yes")

    async def test_pending_readonly_approval_does_not_block_mutating_call(self):
        self.set_policy(read="ask", write="allow")
        read_pending = await self.call_tool("read_file", path="readme.txt", session_id=self.token_a)
        self.assertEqual(read_pending["status"], "pending")

        write_res = await self.call_tool(
            "write_file", path="allowed_write.txt", content="ok", overwrite=True, session_id=self.token_a
        )
        self.assertNotEqual(write_res.get("status"), "pending")
        self.assertEqual((self.project / "allowed_write.txt").read_text(encoding="utf-8"), "ok")

    async def test_different_sessions_do_not_block_each_other(self):
        self.set_policy(read="allow", write="allow")

        entered_a = asyncio.Event()
        release_a = asyncio.Event()
        orig_execute = self.engine.execute

        async def gated_execute(cid, name, args, scope, revision, signature=(), approval_id=None, session=None):
            if args.get("path") == "sess_a.txt":
                entered_a.set()
                await release_a.wait()
            return await orig_execute(cid, name, args, scope, revision, signature, approval_id, session)

        with patch.object(self.engine, "execute", side_effect=gated_execute):
            task_a = asyncio.create_task(
                self.call_tool("write_file", path="sess_a.txt", content="A", overwrite=True, session_id=self.token_a)
            )
            await asyncio.wait_for(entered_a.wait(), timeout=2)

            res_b = await self.call_tool(
                "write_file", path="sess_b.txt", content="B", overwrite=True, session_id=self.token_b
            )
            release_a.set()
            res_a = await task_a

        self.assertNotEqual(res_a.get("status"), "pending")
        self.assertNotEqual(res_b.get("status"), "pending")
        self.assertEqual((self.project / "sess_a.txt").read_text(encoding="utf-8"), "A")
        self.assertEqual((self.project / "sess_b.txt").read_text(encoding="utf-8"), "B")
        self.assertEqual(self.engine.store.approvals()["items"], [])

    async def test_readonly_calls_not_blocked_by_inflight_mutation(self):
        self.set_policy(read="allow", write="allow")

        entered = asyncio.Event()
        release = asyncio.Event()
        orig_execute = self.engine.execute

        async def gated_execute(cid, name, args, scope, revision, signature=(), approval_id=None, session=None):
            if name == "write_file":
                entered.set()
                await release.wait()
            return await orig_execute(cid, name, args, scope, revision, signature, approval_id, session)

        with patch.object(self.engine, "execute", side_effect=gated_execute):
            write_task = asyncio.create_task(
                self.call_tool("write_file", path="busy.txt", content="writing", overwrite=True, session_id=self.token_a)
            )
            await asyncio.wait_for(entered.wait(), timeout=2)

            read_res = await self.call_tool("read_file", path="readme.txt", session_id=self.token_a)
            list_res = await self.call_tool("list_directory", path=".", session_id=self.token_a)
            search_res = await self.call_tool("search_files", query="initial", session_id=self.token_a)
            dry_patch = await self.call_tool(
                "apply_patch",
                path="patch_target.txt",
                expected_sha256=_sha256("line1\nline2\n"),
                edits=[{"old_text": "line1", "new_text": "preview"}],
                dry_run=True,
                session_id=self.token_a,
            )

            release.set()
            write_res = await write_task

        self.assertNotEqual(write_res.get("status"), "pending")
        self.assertIn("initial content", read_res.get("content", ""))
        self.assertNotEqual(list_res.get("status"), "pending")
        self.assertNotEqual(search_res.get("status"), "pending")
        self.assertFalse(dry_patch.get("written"))
        self.assertEqual(self.engine.store.approvals()["items"], [])

    async def test_sequential_mutating_calls_auto_allow_normally(self):
        self.set_policy(read="allow", write="allow")

        r1 = await self.call_tool("write_file", path="seq1.txt", content="one", overwrite=True, session_id=self.token_a)
        r2 = await self.call_tool("write_file", path="seq2.txt", content="two", overwrite=True, session_id=self.token_a)
        r3 = await self.call_tool(
            "apply_patch",
            path="patch_target.txt",
            expected_sha256=_sha256("line1\nline2\n"),
            edits=[{"old_text": "line2", "new_text": "line2-updated"}],
            dry_run=False,
            session_id=self.token_a,
        )

        for res in (r1, r2, r3):
            self.assertNotEqual(res.get("status"), "pending")
        self.assertEqual((self.project / "seq1.txt").read_text(encoding="utf-8"), "one")
        self.assertEqual((self.project / "seq2.txt").read_text(encoding="utf-8"), "two")
        self.assertEqual((self.project / "patch_target.txt").read_text(encoding="utf-8"), "line1\nline2-updated\n")
        self.assertEqual(self.engine.store.approvals()["items"], [])
        self.assertEqual(self.engine._inflight_mutations, {})

    async def test_exception_and_cancellation_release_inflight_slot(self):
        self.set_policy(read="allow", write="allow")

        # 1. Runtime exception during execute releases slot cleanly.
        with patch.object(self.engine, "execute", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                await self.call_tool("write_file", path="err.txt", content="x", overwrite=True, session_id=self.token_a)
        self.assertEqual(self.engine._inflight_mutations, {})

        after_err = await self.call_tool(
            "write_file", path="after_err.txt", content="recovered", overwrite=True, session_id=self.token_a
        )
        self.assertNotEqual(after_err.get("status"), "pending")
        self.assertEqual((self.project / "after_err.txt").read_text(encoding="utf-8"), "recovered")

        # 2. Task cancellation while in-flight also releases slot cleanly.
        entered = asyncio.Event()
        never = asyncio.Event()

        async def hang(*args, **kwargs):
            entered.set()
            await never.wait()

        with patch.object(self.engine, "execute", side_effect=hang):
            task = asyncio.create_task(
                self.call_tool("write_file", path="cancel.txt", content="x", overwrite=True, session_id=self.token_a)
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(self.engine._inflight_mutations, {})
        after_cancel = await self.call_tool(
            "write_file", path="after_cancel.txt", content="ok", overwrite=True, session_id=self.token_a
        )
        self.assertNotEqual(after_cancel.get("status"), "pending")
        self.assertEqual((self.project / "after_cancel.txt").read_text(encoding="utf-8"), "ok")


if __name__ == "__main__":
    unittest.main()
