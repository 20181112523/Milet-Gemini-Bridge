"""验证 Windows 窗口截图的审批和 MCP 图片回传。"""

import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from gemini_bridge.control_store import KEYS
from gemini_bridge.files import add_file_tools
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.owner_auth import OwnerAuth
from gemini_bridge.permission_engine import Permissions, ProtectedMCP
from gemini_bridge.plugins import PluginContext
from gemini_bridge.project_registry import Projects
from gemini_bridge.window_screenshot import DOWNLOAD_TTL, enumerate_windows, register_window_screenshot


class Owner(OwnerAuth):
    issuer = "https://window-test.example.invalid"

    def connections(self):
        return {"local-test": "窗口截图测试"}


class WindowScreenshotTests(unittest.IsolatedAsyncioTestCase):
    title = "测试窗口"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        state, checkout = root / "state", root / "checkout"
        state.mkdir()
        save_ui_lang_pref(state, "en")
        checkout.mkdir()
        config = state / "projects.json"
        config.write_text(json.dumps({"default": "demo", "projects": {
            "demo": {"root": str(checkout), "tasks": {}, "instructions": []},
        }}), encoding="utf-8")
        # 测试仅将临时目录用作项目注册表，模拟截图时无需 Windows 桌面。
        projects = Projects(config, root, state)
        mcp = ProtectedMCP("窗口截图测试")
        owner = Owner(state / "owner.sqlite3", Owner.issuer, "测试窗口")
        context = PluginContext(mcp, projects, state, owner)
        add_file_tools(mcp, root, state, projects=projects)
        register_window_screenshot(context)
        self.engine = Permissions(mcp, projects, owner, state / "control.sqlite3", context)
        self.cid = next(iter(owner.connections()))
        self.owner = owner
        self.projects = projects
        self.state = state
        self.revision = 0
        self.identity = (42, 10, 20, "TestWindow")
        module = "gemini_bridge.window_screenshot"
        self.find_window = self.enterContext(patch(f"{module}.find_window", return_value=self.identity))
        self.png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jGZkAAAAASUVORK5CYII="
        )
        self.capture = self.enterContext(patch(f"{module}.capture_window", return_value=self.png))

    def set_read_policy(self, mode):
        policy = dict.fromkeys(KEYS, "deny")
        policy.update(connectionId=self.cid, read=mode, tasks={}, plugins={})
        self.engine.store.save("demo", policy, self.revision, self.projects.config["projects"], set())
        self.revision += 1

    async def request(self, **options):
        self.set_read_policy("ask")
        receipt = await self.engine.call(self.cid, "window_screenshot", {"window_title": self.title, **options})
        self.assertEqual(receipt.structuredContent["status"], "pending")
        self.capture.assert_not_called()
        return receipt.structuredContent["id"]

    async def approve(self, approval_id):
        item = self.engine.store.decide(approval_id, "allow_once", instance=Owner.issuer)
        self.assertIn(self.title, item["impact"])
        with self.engine.store.tx() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        await self.engine.run_approved(row)
        return await self.engine.call(self.cid, "approval_status", {"id": approval_id})

    def assert_screenshot(self, result, summary, *, lang="en"):
        target = Path(summary["screenshot_path"])
        self.assertEqual(target.read_bytes(), self.png)
        self.assertEqual(summary["mime_type"], "image/png")
        ticket = urlsplit(summary["download_url"]).path.rsplit("/", 1)[1]
        info = self.owner.consume_download_ticket(ticket)
        self.assertEqual(info["path"], str(target))
        self.engine.verify_ticket(info)
        self.assertIsNone(self.owner.consume_download_ticket(ticket))
        self.assertTrue(all(item.type == "text" for item in result.content))
        self.assertNotIn("image_base64", summary)
        self.capture.assert_called_once_with(self.title, self.identity, lang=lang)

    async def test_approved_capture_returns_metadata(self):
        result = await self.approve(await self.request())
        self.assertEqual(result.structuredContent["status"], "succeeded")
        self.assert_screenshot(result, result.structuredContent["result"])

    async def test_language_change_keeps_pending_approval_valid(self):
        approval_id = await self.request()
        store = self.engine.store
        card, = store.approvals()["items"]
        self.assertIn("Capture the Windows window", card["impact"])
        self.assertEqual(card["allowOptions"][0]["label"], "Allow all")
        self.assertEqual(store.activity(None)["items"][0]["summary"], card["impact"])

        save_ui_lang_pref(self.state, "zh-CN")
        result = await self.approve(approval_id)
        self.assertEqual(result.structuredContent["status"], "succeeded")
        self.assert_screenshot(result, result.structuredContent["result"], lang="zh-CN")
        finished, = store.approvals()["items"]
        self.assertEqual(finished["impact"], card["impact"])
        self.assertIn("截取 Windows 窗口", store.activity(None)["items"][0]["summary"])

        second = await self.engine.call(self.cid, "window_screenshot", {"window_title": self.title})
        pending = next(item for item in store.approvals()["items"] if item["id"] == second.structuredContent["id"])
        self.assertIn("截取 Windows 窗口", pending["impact"])
        self.assertEqual(pending["allowOptions"][0]["label"], "允许全部")

    async def test_read_image_reads_capture_without_copy(self):
        self.set_read_policy("allow")
        result = await self.engine.call(self.cid, "window_screenshot", {"window_title": self.title})
        summary = result.structuredContent
        self.assert_screenshot(result, summary)
        args = {"path": summary["screenshot_path"]}
        image_result = await self.engine.call(self.cid, "read_image", args)
        image, = [item for item in image_result.content if item.type == "image"]
        self.assertEqual(image.mimeType, "image/png")
        self.assertEqual(base64.b64decode(image.data, validate=True), self.png)
        with self.assertRaisesRegex(PermissionError, "expired or belongs to another connection"):
            self.engine.resolver.resolve("another-connection", "read_image", args)
        with self.assertRaises(PermissionError):
            await self.engine.call(self.cid, "read_file", args)
        with self.engine.store.tx() as db:
            db.execute("UPDATE window_captures SET expires=0")
        save_ui_lang_pref(self.state, "zh-CN")
        with self.assertRaisesRegex(PermissionError, "截图已过期"):
            await self.engine.call(self.cid, "read_image", args)

    async def test_deny_does_not_capture(self):
        self.set_read_policy("deny")
        with self.assertRaises(PermissionError):
            await self.engine.call(self.cid, "window_screenshot", {"window_title": self.title})
        self.capture.assert_not_called()

    async def test_window_replaced_after_queueing_requires_new_approval(self):
        approval_id = await self.request()
        self.find_window.return_value = (43, 10, 20, "TestWindow")
        result = await self.approve(approval_id)
        self.assertEqual(result["status"], "stale")
        self.capture.assert_not_called()

    async def test_capture_cleans_expired_cache_before_saving(self):
        self.set_read_policy("allow")
        captures_dir = self.state.resolve() / "window-captures"
        captures_dir.mkdir(parents=True, exist_ok=True)
        expired_file = captures_dir / f"window-upright-{'0' * 32}.png"
        fresh_file = captures_dir / f"window-upright-{'1' * 32}.png"
        expired_file.write_bytes(self.png)
        fresh_file.write_bytes(self.png)
        now = time.time()
        old_time = now - DOWNLOAD_TTL - 60
        os.utime(expired_file, (old_time, old_time))
        with self.engine.store.tx() as db:
            db.execute("INSERT INTO window_captures VALUES (?, ?, ?, ?)",
                       (str(expired_file), self.cid, "demo", now - 60))
            db.execute("INSERT INTO window_captures VALUES (?, ?, ?, ?)",
                       (str(fresh_file), self.cid, "demo", now + DOWNLOAD_TTL))

        result = await self.engine.call(self.cid, "window_screenshot", {"window_title": self.title})
        self.assert_screenshot(result, result.structuredContent)
        self.assertFalse(expired_file.exists())
        self.assertTrue(fresh_file.exists())
        with self.engine.store.tx() as db:
            rows = {row["path"] for row in db.execute("SELECT path FROM window_captures").fetchall()}
        self.assertNotIn(str(expired_file), rows)
        self.assertIn(str(fresh_file), rows)
        self.assertIn(result.structuredContent["screenshot_path"], rows)

    async def test_disabled_drive_blocks_window_tools_before_window_lookup(self):
        self.set_read_policy("allow")
        self.projects.config["projects"]["demo"]["root"] = self.state.anchor
        with patch.dict(os.environ, GEMINI_BRIDGE_ALLOW_DRIVE_ROOTS="0"):
            for name, args in (("list_windows", {}), ("window_screenshot", {"window_title": self.title})):
                with self.assertRaisesRegex(PermissionError, "Drive-root"):
                    await self.engine.call(self.cid, name, args)
        self.find_window.assert_not_called()
        self.capture.assert_not_called()

    async def test_list_windows_reuses_read_policy_and_approval(self):
        sample = {
            "windows": [
                {"title": "Editor - main.py", "process_name": "Code.exe", "width": 1280, "height": 800, "unique_title": True},
            ],
            "total": 1,
            "truncated": False,
        }
        with patch("gemini_bridge.window_screenshot.enumerate_windows", return_value=sample) as enum_mock:
            self.set_read_policy("deny")
            with self.assertRaises(PermissionError):
                await self.engine.call(self.cid, "list_windows", {"query": "Editor"})
            enum_mock.assert_not_called()

            self.set_read_policy("ask")
            pending = await self.engine.call(self.cid, "list_windows", {"query": "Editor", "limit": 10})
            self.assertEqual(pending.structuredContent["status"], "pending")
            enum_mock.assert_not_called()
            card, = self.engine.store.approvals()["items"]
            self.assertIn("List visible Windows top-level window titles", card["impact"])

            approval_id = pending.structuredContent["id"]
            self.engine.store.decide(approval_id, "allow_once", instance=Owner.issuer)
            with self.engine.store.tx() as db:
                row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            await self.engine.run_approved(row)
            status = await self.engine.call(self.cid, "approval_status", {"id": approval_id})
            self.assertEqual(status.structuredContent["status"], "succeeded")
            self.assertEqual(status.structuredContent["result"], sample)
            enum_mock.assert_called_once_with(query="Editor", limit=10)

            enum_mock.reset_mock()
            self.set_read_policy("allow")
            direct = await self.engine.call(self.cid, "list_windows", {})
            self.assertEqual(direct.structuredContent, sample)
            enum_mock.assert_called_once_with(query=None, limit=40)

    def test_enumerate_windows_filters_marks_duplicates_and_hides_paths(self):
        fake_windows = [
            (1, "Notes", (0, 0, 800, 600), 101, "notepad.exe", True),
            (2, "Notes", (10, 10, 810, 610), 102, "notepad.exe", True),
            (3, "Gemini Bridge", (0, 0, 1024, 768), 103, "msedge.exe", True),
            (4, "   ", (0, 0, 400, 300), 104, "empty.exe", True),
            (5, "Hidden", (0, 0, 400, 300), 105, "hidden.exe", False),
            (6, "ZeroSized", (10, 10, 10, 10), 106, "zero.exe", True),
            (7, "Bad\nTitle", (0, 0, 400, 300), 107, "bad.exe", True),
        ]
        by_hwnd = {item[0]: item for item in fake_windows}

        class FakeWin32Gui:
            @staticmethod
            def EnumWindows(callback, _):
                for item in fake_windows:
                    callback(item[0], None)

            @staticmethod
            def GetWindowText(hwnd):
                return by_hwnd[hwnd][1]

            @staticmethod
            def GetWindowRect(hwnd):
                return by_hwnd[hwnd][2]

        class FakeWin32Process:
            @staticmethod
            def GetWindowThreadProcessId(hwnd):
                return (1, by_hwnd[hwnd][3])

        class FakePyWinTypes:
            error = OSError

        pid_names = {item[3]: item[4] for item in fake_windows}
        with (
            patch.dict("sys.modules", {
                "win32gui": FakeWin32Gui,
                "win32process": FakeWin32Process,
                "pywintypes": FakePyWinTypes,
            }),
            patch("gemini_bridge.window_screenshot._is_visible_top_level_window",
                  side_effect=lambda hwnd: by_hwnd[hwnd][5]),
            patch("gemini_bridge.window_screenshot._process_basename",
                  side_effect=lambda pid: pid_names.get(pid)),
        ):
            all_res = enumerate_windows()
            self.assertEqual(all_res["total"], 3)
            self.assertFalse(all_res["truncated"])
            self.assertEqual([w["title"] for w in all_res["windows"]], ["Notes", "Notes", "Gemini Bridge"])
            self.assertEqual([w["unique_title"] for w in all_res["windows"]], [False, False, True])
            for w in all_res["windows"]:
                self.assertEqual(set(w.keys()), {"title", "process_name", "width", "height", "unique_title"})

            by_proc = enumerate_windows(query="msedge")
            self.assertEqual(by_proc["total"], 1)
            self.assertEqual(by_proc["windows"][0]["title"], "Gemini Bridge")
            self.assertTrue(by_proc["windows"][0]["unique_title"])

            limited = enumerate_windows(query="notes", limit=1)
            self.assertEqual(limited["total"], 2)
            self.assertTrue(limited["truncated"])
            self.assertEqual(len(limited["windows"]), 1)
            self.assertFalse(limited["windows"][0]["unique_title"])
