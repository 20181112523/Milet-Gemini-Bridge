import asyncio
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from gemini_bridge.command_policy import command_prefix
from gemini_bridge.control_store import KEYS, Problem, Store
from gemini_bridge.git_tools import _EXEC_SUBCOMMANDS, _build_git_env, _validate_args, add_git_tools
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.permission_engine import ProtectedMCP
from gemini_bridge.permission_scope import Scope
from gemini_bridge.plugins import PluginContext
from gemini_bridge.project_registry import Projects
from gemini_bridge.service import build_app


class CommandPolicyTests(unittest.TestCase):
    def test_similar_requires_one_simple_non_high_risk_command(self):
        self.assertEqual(command_prefix("npm run dev"), "npm")
        for value in ("npm run test && printf extra", "npm run test\nprintf extra",
                      "npm test | grep result", "npm test > output", "npm run $(printf test)",
                      "npm `printf test`", "env npm test", "git -C demo push", "SUDO npm test"):
            with self.subTest(value=value):
                self.assertIsNone(command_prefix(value))

    def test_approval_decisions_are_recorded_in_activity(self):
        cases = (
            ("allow_once", "已批准（仅本次）。", False),
            ("allow_all", "已允许全部并更新项目策略。", True),
            ("allow_similar", "已加入同类放行。", True),
        )
        for decision, summary, changes_policy in cases:
            with self.subTest(decision=decision), TemporaryDirectory() as name:
                save_ui_lang_pref(Path(name), "zh-CN")
                store = Store(Path(name) / "control.sqlite3")
                store.sync_links("test", {"link": "test connection"})
                args = {"command": "echo hello"}
                snapshot = {"permissions": ["command"], "signature": []}
                with store.tx() as db:
                    aid = store.enqueue(
                        db, "test", "link", "demo", "run_command", [name], "fixture",
                        None, args, snapshot, 0,
                    )

                store.decide(aid, decision, instance="test")
                with self.assertRaisesRegex(Problem, "审批已处理"):
                    store.decide(aid, decision, instance="test")

                activity = store.activity(None)["items"]
                self.assertEqual(
                    [(item["action"], item["status"]) for item in activity],
                    [("run_command", "approved")]
                    + ([("policy.save", "succeeded")] if changes_policy else [])
                    + [("run_command", "pending")],
                )
                self.assertTrue(all(item["approvalId"] == aid for item in activity))
                self.assertEqual(activity[0]["summary"], summary)
                with store.tx() as db:
                    row = db.execute("SELECT args, snapshot FROM approvals WHERE id=?", (aid,)).fetchone()
                self.assertEqual(json.loads(row["args"]), args)
                self.assertEqual(json.loads(row["snapshot"])["signature"], snapshot["signature"])

    def test_clear_activity_removes_events_only(self):
        with TemporaryDirectory() as name:
            save_ui_lang_pref(Path(name), "zh-CN")
            store = Store(Path(name) / "control.sqlite3")
            store.sync_links("test", {"link": "test connection"})
            with store.tx() as db:
                aid = store.enqueue(
                    db, "test", "link", "demo", "run_command", [name], "fixture",
                    None, {"command": "echo hi"}, {"permissions": ["command"]}, 0,
                )
            self.assertEqual(len(store.activity(None)["items"]), 1)
            self.assertEqual(store.clear_activity(), {"cleared": 1})
            self.assertEqual(store.activity(None)["items"], [])
            self.assertEqual(store.approvals(None)["items"][0]["id"], aid)
            with store.tx() as db:
                store.event(db, aid, "link", "demo", "run_command", "succeeded", "ok")
            from gemini_bridge import native_host
            with patch("gemini_bridge.native_host.health", return_value=("live", {})):
                reply = native_host.dispatch({"v": 1, "op": "activity.clear"}, directory=Path(name))
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(reply["data"], {"cleared": 1})
            self.assertEqual(store.activity(None)["items"], [])

    def test_similar_approval_is_atomic_and_preserves_other_settings(self):
        with TemporaryDirectory() as name:
            save_ui_lang_pref(Path(name), "zh-CN")
            store = Store(Path(name) / "control.sqlite3")
            store.sync_links("test", {"link": "test connection"})
            policy = dict.fromkeys(KEYS, "deny")
            policy.update(connectionId="link", read="allow", tasks={}, plugins={})
            projects = {"demo": {"tasks": {}}}
            saved = store.save("demo", policy, 0, projects, set(), commands=True)
            self.assertEqual(saved["policy"]["command"], "ask")
            with store.tx() as db:
                ids = [store.enqueue(
                    db, "test", "link", "demo", "run_command", [name], "fixture", None,
                    {"command": cmd}, {"permissions": ["command"], "signature": []}, 1,
                ) for cmd in ("npm run test", "npm run test && printf extra")]
            items = {item["id"]: item for item in store.approvals()["items"]}
            self.assertEqual([o["decision"] for o in items[ids[0]]["allowOptions"]], ["allow_similar", "allow_all"])
            self.assertEqual(items[ids[0]]["allowOptions"][0]["label"], "允许同类 (npm)")
            self.assertEqual([o["decision"] for o in items[ids[1]]["allowOptions"]], ["allow_all"])
            with self.assertRaisesRegex(Problem, "不能加入同类"):
                store.decide(ids[1], "allow_similar", instance="test")
            store.decide(ids[0], "allow_similar", instance="test")
            with store.tx() as db:
                version, updated = store.policy(db, "link", "demo")
                rows = dict(db.execute("SELECT id,status FROM approvals"))
                snapshot = json.loads(db.execute("SELECT snapshot FROM approvals WHERE id=?", (ids[0],)).fetchone()[0])
            self.assertEqual(version, 2)
            self.assertEqual(updated, dict(policy, command="ask", commandAllowPrefixes=["npm"]))
            self.assertEqual(rows, {ids[0]: "approved", ids[1]: "stale"})
            self.assertEqual(snapshot["decision"], "allow_similar")

    def test_register_catalog_reset_keeps_command_denied_and_enables_wal(self):
        with TemporaryDirectory() as name:
            store = Store(Path(name) / "control.sqlite3")
            with store.read_tx() as db:
                mode = db.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("INSERT INTO connections VALUES ('x', 'y')")

            links = {"link": "Gemini · 11111111"}
            store.sync_links("inst", links)
            cfg_v1 = {"projects": {"demo": {"root": "/tmp/v1", "tasks": {}}}, "plugins": []}
            store.register_catalog("inst", cfg_v1, links)
            policy = dict.fromkeys(KEYS, "deny")
            policy.update(connectionId="link", read="allow", command="deny", commandAllowPrefixes=[], tasks={}, plugins={})
            store.save("demo", policy, 0, cfg_v1["projects"], set(), commands=True)

            # Mutating the project spec resets policy and MUST keep command="deny" (never escalate to "ask").
            cfg_v2 = {"projects": {"demo": {"root": "/tmp/v2", "tasks": {}}}, "plugins": []}
            store.register_catalog("inst", cfg_v2, links)
            with store.read_tx() as db:
                rev, reset_policy = store.policy(db, "link", "demo")
            self.assertEqual(rev, 2)
            self.assertEqual(reset_policy["command"], "deny")
            self.assertEqual(reset_policy["commandAllowPrefixes"], [])
            self.assertEqual(Scope("demo", ("command",), [], "").mode(reset_policy), "deny")

    def test_private_link_confirmation_survives_restart_until_url_changes(self):
        with TemporaryDirectory() as name:
            store = Store(Path(name) / "control.sqlite3")
            links = {"link-secret": "Gemini 客户端"}
            cfg = {"projects": {"demo": {"root": "/tmp/demo", "tasks": {}}}, "plugins": []}
            store.sync_links("https://bridge.example", links)
            store.register_catalog("https://bridge.example", cfg, links, private_cid="link-secret")

            def connected():
                with store.read_tx() as db:
                    return db.execute("SELECT 1 FROM connected_links WHERE instance=?", ("https://bridge.example",)).fetchone() is not None

            self.assertFalse(connected())
            store.confirm_private_link("https://bridge.example", "link-secret")
            self.assertTrue(connected())
            # Same secret keeps the connection confirmed across restarts and
            # across the tunnel's localhost -> public origin switch.
            store.register_catalog("https://bridge.example", cfg, links, private_cid="link-secret")
            self.assertTrue(connected())
            store.sync_links("http://127.0.0.1:47645", links)
            store.register_catalog("http://127.0.0.1:47645", cfg, links, private_cid="link-secret")
            store.sync_links("https://bridge.example", links)
            store.register_catalog("https://bridge.example", cfg, links, private_cid="link-secret")
            self.assertTrue(connected())
            # Rotating the secret URL requires a fresh confirmation.
            rotated = {"link-rotated": "Gemini 客户端"}
            store.sync_links("https://bridge.example", rotated)
            store.register_catalog("https://bridge.example", cfg, rotated, private_cid="link-rotated")
            self.assertFalse(connected())
            store.confirm_private_link("https://bridge.example", "link-rotated")
            self.assertTrue(connected())

    def test_git_tools_env_allowlist_arg_validation_and_schema(self):
        with patch.dict(os.environ, {
            "GEMINI_BRIDGE_TUNNEL_TOKEN": "top-secret-token",
            "GEMINI_BRIDGE_INTERNAL_KEY": "do-not-leak",
            "UNRELATED_SECRET": "hidden",
        }):
            env = _build_git_env()
        self.assertNotIn("GEMINI_BRIDGE_TUNNEL_TOKEN", env)
        self.assertNotIn("GEMINI_BRIDGE_INTERNAL_KEY", env)
        self.assertNotIn("UNRELATED_SECRET", env)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertIn("PATH", env)

        blocked = (Path("/protected/secret"),)
        # Valid commit messages starting with -c/-C and post-"--" paths must not be rejected.
        _validate_args(["-m", "-Clean up"], blocked, subcommand="commit")
        _validate_args(["-m", "-c note"], blocked, subcommand="commit")
        _validate_args(["--", "-Cfile.txt", "-c-name"], blocked, subcommand="add")
        # Dangerous flags outside message values and post-"--" must still be rejected.
        for bad_args, sub in (
            (["-c", "core.editor=evil"], "commit"),
            (["-C", "/tmp"], "status"),
            (["-m", "-c", "core.pager=evil"], "log"),
            (["fetch", "file:///etc/passwd"], "fetch"),
        ):
            with self.subTest(bad_args=bad_args, sub=sub), self.assertRaises(ValueError):
                _validate_args(bad_args, blocked, subcommand=sub)
        with self.assertRaises(PermissionError):
            _validate_args(["--", str(blocked[0] / "key")], blocked, subcommand="add")

        # git_exec schema must match scoped_git (no permanently denied clone/stash).
        self.assertNotIn("clone", _EXEC_SUBCOMMANDS)
        self.assertNotIn("stash", _EXEC_SUBCOMMANDS)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            if os.name == "nt":
                self.enterContext(patch.object(Path, "home", return_value=root / "_fake_home"))
                self.enterContext(patch.dict(os.environ, {
                    "LOCALAPPDATA": str(root / "_local"),
                    "APPDATA": str(root / "_roaming"),
                }))
            state = root / "state"
            proj = root / "proj"
            state.mkdir()
            proj.mkdir()
            cfg = state / "projects.json"
            cfg.write_text(json.dumps({"default": "demo", "projects": {"demo": {"root": str(proj), "tasks": {}}}}))
            mcp = ProtectedMCP("git-schema-test")
            add_git_tools(mcp, root, state, Projects(cfg, root, state))
            tool = mcp._tool_manager.get_tool("git_exec")
            enum_vals = tool.parameters["properties"]["subcommand"]["enum"]
            self.assertNotIn("clone", enum_vals)
            self.assertNotIn("stash", enum_vals)

    def test_plugin_register_tools_rejects_reserved_session_params(self):
        mcp = ProtectedMCP("plugin-guard-test")

        @mcp.tool()
        def bad_session_id(session_id: str) -> dict:
            return {"ok": True}

        @mcp.tool()
        def bad_session_token(session_token: str) -> dict:
            return {"ok": True}

        @mcp.tool()
        def good_tool(browser_session_id: str) -> dict:
            return {"ok": True}

        ctx = PluginContext(mcp, None, Path("."), None)
        with self.assertRaisesRegex(ValueError, "session_id"):
            ctx.register_tools(["bad_session_id"], lambda *_: None)
        with self.assertRaisesRegex(ValueError, "session_token"):
            ctx.register_tools(["bad_session_token"], lambda *_: None)
        ctx.register_tools(["good_tool"], lambda *_: None)
        self.assertIn("good_tool", ctx.tools)

    def test_service_cleanup_survives_sqlite_error_and_healthz_checks_nonce(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            if os.name == "nt":
                self.enterContext(patch.object(Path, "home", return_value=root / "_fake_home"))
                self.enterContext(patch.dict(os.environ, {
                    "LOCALAPPDATA": str(root / "_local"),
                    "APPDATA": str(root / "_roaming"),
                }))
            state = root / "state"
            proj = root / "proj"
            state.mkdir()
            proj.mkdir()
            (state / "projects.json").write_text(json.dumps({
                "default": "demo", "projects": {"demo": {"root": str(proj), "tasks": {}, "instructions": []}},
            }))
            origin, secret, nonce = "https://svc-test.example", "svc-test-secret-0123456789abcdef", "nonce-xyz"
            calls = []

            def flaky_purge(_self):
                calls.append(len(calls) + 1)
                if len(calls) == 1:
                    raise sqlite3.OperationalError("database is locked")
                return 0

            real_sleep = asyncio.sleep

            async def fast_cleanup_sleep(delay):
                if delay >= 300:
                    await real_sleep(0.01)
                else:
                    await real_sleep(delay)

            async def exercise():
                with patch("gemini_bridge.owner_auth.OwnerAuth.purge_expired", flaky_purge), \
                     patch("gemini_bridge.service.asyncio.sleep", side_effect=fast_cleanup_sleep):
                    app = build_app(
                        state, 48777, origin, nonce=nonce, plugins=[],
                        auth_mode="secret-url", secret_token=secret,
                    )
                    async with app.router.lifespan_context(app), httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url=origin,
                    ) as client:
                        # Give cleanup task time to recover after sqlite3.OperationalError and run again.
                        for _ in range(50):
                            if len(calls) >= 2:
                                break
                            await real_sleep(0.02)
                        bad = await client.get("/healthz", headers={"X-Gemini-Bridge-Check": "wrong"})
                        self.assertEqual(bad.status_code, 200)
                        self.assertIsNone(bad.headers.get("x-gemini-bridge-enforcement"))
                        missing = await client.get("/healthz")
                        self.assertEqual(missing.status_code, 200)
                        self.assertIsNone(missing.headers.get("x-gemini-bridge-enforcement"))
                        good = await client.get("/healthz", headers={"X-Gemini-Bridge-Check": nonce})
                        self.assertEqual(good.status_code, 200)
                        self.assertEqual(good.headers.get("x-gemini-bridge-enforcement"), "v1")
                        self.assertEqual(good.headers.get("x-gemini-bridge-catalog"), origin)

            asyncio.run(exercise())
            self.assertGreaterEqual(len(calls), 2)

    def test_scoped_git_allows_safe_common_args_and_rejects_unsafe(self):
        from gemini_bridge.permission_scope import scoped_git

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            if os.name == "nt":
                self.enterContext(patch.object(Path, "home", return_value=root / "_fake_home"))
                self.enterContext(patch.dict(os.environ, {
                    "LOCALAPPDATA": str(root / "_local"),
                    "APPDATA": str(root / "_roaming"),
                }))
            state = root / "state"
            proj = root / "proj"
            state.mkdir()
            proj.mkdir()
            (proj / "a.py").write_text("x = 1\n", encoding="utf-8")
            cfg = state / "projects.json"
            cfg.write_text(json.dumps({"default": "demo", "projects": {"demo": {"root": str(proj), "tasks": {}}}}))
            projects = Projects(cfg, root, state)

            # git_read allows rev ranges (a..b, a...b) while rejecting traversal/malformed ranges
            self.assertEqual(scoped_git({"action": "diff", "args": ["main...HEAD", "--stat"]}, proj, projects)[0], ("read",))
            self.assertEqual(scoped_git({"action": "log", "args": ["HEAD~2..HEAD", "--oneline"]}, proj, projects)[0], ("read",))
            for bad in (["../secret"], ["a..b..c"], ["..HEAD"], ["main.."]):
                with self.subTest(bad=bad), self.assertRaises(PermissionError):
                    scoped_git({"action": "diff", "args": bad}, proj, projects)

            # git_exec add/restore accept explicit paths with or without "--"
            rights, paths = scoped_git({"subcommand": "add", "args": ["a.py"]}, proj, projects)
            self.assertEqual(rights, ("write",))
            self.assertEqual(paths, [proj.resolve(), (proj / "a.py").resolve()])
            self.assertEqual(scoped_git({"subcommand": "restore", "args": ["a.py"]}, proj, projects)[0], ("write",))
            with self.assertRaises(PermissionError):
                scoped_git({"subcommand": "add", "args": ["-A"]}, proj, projects)
            with self.assertRaises(PermissionError):
                scoped_git({"subcommand": "rm", "args": ["a.py"]}, proj, projects)

            # git_exec branch creation and push -u
            self.assertEqual(scoped_git({"subcommand": "checkout", "args": ["-b", "feat/demo"]}, proj, projects)[0], ("write", "delete"))
            self.assertEqual(scoped_git({"subcommand": "checkout", "args": ["-b", "feat/demo", "main"]}, proj, projects)[0], ("write", "delete"))
            self.assertEqual(scoped_git({"subcommand": "switch", "args": ["--create", "feat/demo"]}, proj, projects)[0], ("write", "delete"))
            with patch("gemini_bridge.permission_scope.git", return_value=b"origin\n"):
                self.assertEqual(scoped_git({"subcommand": "push", "args": ["-u", "origin", "feat/demo"]}, proj, projects)[0], ("push",))
                with self.assertRaises(PermissionError):
                    scoped_git({"subcommand": "push", "args": ["--force", "origin", "feat/demo"]}, proj, projects)
                with self.assertRaises(PermissionError):
                    scoped_git({"subcommand": "push", "args": ["-u", "--delete", "origin", "feat/demo"]}, proj, projects)

            # commit still requires -m <msg>
            self.assertEqual(scoped_git({"subcommand": "commit", "args": ["-m", "ok"]}, proj, projects)[0], ("write",))
            with self.assertRaises(PermissionError):
                scoped_git({"subcommand": "commit", "args": ["--amend", "-m", "nope"]}, proj, projects)


if __name__ == "__main__":
    unittest.main()
