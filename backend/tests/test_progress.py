import asyncio
import json
from itertools import count
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import jsonschema

from gemini_bridge.control_store import Problem, Store
from gemini_bridge.native_host import dispatch
from gemini_bridge.owner_auth import secret_connection_id
from gemini_bridge.service import build_app


class ProgressUpdatesTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        if os.name == "nt":
            for sub in ("_fake_home", "_local", "_roaming"):
                (self.root / sub).mkdir(exist_ok=True)
            self.enterContext(patch.object(Path, "home", return_value=self.root / "_fake_home"))
            self.enterContext(patch.dict(os.environ, {
                "LOCALAPPDATA": str(self.root / "_local"),
                "APPDATA": str(self.root / "_roaming"),
            }))
        self.state = self.root / "state"
        self.state.mkdir()
        self.project_dir = self.root / "demo"
        self.project_dir.mkdir()
        (self.state / "projects.json").write_text(
            json.dumps({"default": "demo", "projects": {"demo": {"root": str(self.project_dir), "tasks": {}}}}),
            encoding="utf-8",
        )

    def test_store_record_normalizes_and_scopes_session(self):
        store = Store(self.state / "control.sqlite3", note_instance="inst-1")
        store.sync_links("inst-1", {"C1": "Gemini"})
        ticket = store.chat_ticket("inst-1", "C1", "/app/chat-1")["sessionToken"]

        entry = store.record_progress(
            "C1",
            "  正在排查  权限校验  ",
            stage="PLAN",
            step=" 2/4 ",
            plan=[
                {"item": "读取 permission_engine", "status": "done"},
                {"item": "补充回归测试", "status": "IN_PROGRESS"},
                "检查前端渲染",
                {"item": "", "status": "done"},
            ],
            need_attention=True,
            session_token=ticket,
            project="demo",
        )
        self.assertEqual(entry["stage"], "plan")
        self.assertEqual(entry["summary"], "正在排查 权限校验")
        self.assertEqual(entry["step"], "2/4")
        self.assertEqual(entry["sessionPath"], "/app/chat-1")
        self.assertTrue(entry["needAttention"])
        self.assertEqual(
            entry["plan"],
            [
                {"item": "读取 permission_engine", "status": "done"},
                {"item": "补充回归测试", "status": "in_progress"},
                {"item": "检查前端渲染", "status": "pending"},
            ],
        )

        listed = store.list_progress(10)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], entry["id"])

        with self.assertRaises(Problem):
            store.record_progress("C1", "   ")

    def test_mcp_report_progress_delivers_notes_and_appears_in_dashboard(self):
        origin, secret = "https://progress.example", "progress-test-secret"
        app = build_app(
            self.state,
            48768,
            origin,
            nonce="fixture",
            plugins=[],
            auth_mode="secret-url",
            secret_token=secret,
        )

        def native(op, **fields):
            with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                reply = dispatch({"v": 1, "op": op, **fields}, self.state)
            self.assertTrue(reply["ok"], reply)
            return reply["data"]

        cid = secret_connection_id(secret)

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=origin,
                headers={"Accept": "application/json, text/event-stream"},
            ) as client:
                request_ids = count(1)

                async def request(method, **params):
                    response = await client.post(
                        "/mcp/" + secret,
                        json={
                            "jsonrpc": "2.0",
                            "id": next(request_ids),
                            "method": method,
                            "params": params,
                        },
                    )
                    return response.json()["result"]

                ticket = native("session.ticket", cid=cid, path="/app/live-chat")["sessionToken"]
                native("notes.enqueue", text="先别改 CSS", cid=cid, sessionPath="/app/live-chat")

                call_res = await request(
                    "tools/call",
                    name="report_progress",
                    arguments={
                        "session_token": ticket,
                        "stage": "edit",
                        "step": "1/2",
                        "summary": "准备修改后端进度存储",
                        "plan": [{"item": "新增 progress_updates 表", "status": "in_progress"}],
                        "need_attention": False,
                    },
                )
                self.assertFalse(call_res["isError"], call_res)
                result = call_res["structuredContent"]
                self.assertTrue(result["ok"])
                self.assertTrue(result["id"])
                self.assertNotIn("summary", result)
                self.assertNotIn("plan", result)
                self.assertEqual(len(result.get("_owner_messages", [])), 1)
                self.assertEqual(result["_owner_messages"][0]["text"], "先别改 CSS")

                dash = native("dashboard.get", chatPath="/app/live-chat")
                self.assertTrue(dash["capabilities"]["progressUpdates"])
                self.assertEqual(len(dash["progressUpdates"]), 1)
                self.assertEqual(dash["progressUpdates"][0]["summary"], "准备修改后端进度存储")

                # Disabled session cannot call report_progress
                native("session.mode", cid=cid, path="/app/live-chat", mode="disabled")
                disabled_res = await request(
                    "tools/call",
                    name="report_progress",
                    arguments={"session_token": ticket, "summary": "should fail"},
                )
                self.assertTrue(disabled_res["isError"], disabled_res)

        asyncio.run(exercise())

    def test_progress_hint_cadence_and_reset(self):
        origin, secret = "https://progress-hint.example", "progress-hint-secret"
        app = build_app(
            self.state,
            48769,
            origin,
            nonce="fixture",
            plugins=[],
            auth_mode="secret-url",
            secret_token=secret,
        )

        def native(op, **fields):
            with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                reply = dispatch({"v": 1, "op": op, **fields}, self.state)
            self.assertTrue(reply["ok"], reply)
            return reply["data"]

        cid = secret_connection_id(secret)
        policy = dict(
            connectionId=cid,
            read="allow",
            write="ask",
            command="deny",
            delete="deny",
            push="deny",
            power="deny",
            tasks={},
            plugins={},
        )
        native("policy.save", projectId="demo", policy=policy, revision=0)

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=origin,
                headers={"Accept": "application/json, text/event-stream"},
            ) as client:
                request_ids = count(1)

                async def request(method, **params):
                    response = await client.post(
                        "/mcp/" + secret,
                        json={
                            "jsonrpc": "2.0",
                            "id": next(request_ids),
                            "method": method,
                            "params": params,
                        },
                    )
                    return response.json()["result"]

                ticket = native("session.ticket", cid=cid, path="/app/cadence-chat")["sessionToken"]
                tools = {tool["name"]: tool for tool in (await request("tools/list"))["tools"]}

                async def list_dir():
                    res = await request(
                        "tools/call",
                        name="list_directory",
                        arguments={"session_token": ticket, "path": "."},
                    )
                    self.assertFalse(res["isError"], res)
                    data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
                    if tools["list_directory"].get("outputSchema"):
                        jsonschema.validate(data, tools["list_directory"]["outputSchema"])
                    return data

                # Calls 1..11: no hint yet; Call 12: cadence hint appears (web session only)
                for _ in range(11):
                    self.assertNotIn("_progress_hint", await list_dir())
                twelfth = await list_dir()
                self.assertIn("_progress_hint", twelfth)
                self.assertIn("report_progress", twelfth["_progress_hint"])

                # Call 13: cooldown active after hint fired
                self.assertNotIn("_progress_hint", await list_dir())

                # Calling report_progress resets cadence counter
                prog = await request(
                    "tools/call",
                    name="report_progress",
                    arguments={"session_token": ticket, "summary": "已汇报阶段进度"},
                )
                self.assertFalse(prog["isError"], prog)
                for _ in range(11):
                    self.assertNotIn("_progress_hint", await list_dir())
                self.assertIn("_progress_hint", await list_dir())

                # Non-web (desktop app) sessions without a Gemini web chat path never emit _progress_hint
                import threading
                from gemini_bridge.permission_engine import Permissions
                engine = object.__new__(Permissions)
                engine._progress_lock = threading.Lock()
                engine._progress_cadence = {}
                for _ in range(15):
                    self.assertIsNone(engine._record_progress_cadence(cid, None, "list_directory"))
                    self.assertIsNone(engine._record_progress_cadence(cid, {"token": "app-sess", "path": ""}, "list_directory"))

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
