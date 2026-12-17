import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from gemini_bridge.connection_diagnostics import ConnectionTrace
from gemini_bridge.desktop_ui import DesktopBridgeApi, ServiceController
from gemini_bridge.service import build_app


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def test_bounded_newest_first(self):
        trace = ConnectionTrace()
        for i in range(55):
            trace.record(str(i))
        self.assertEqual(trace.snapshot(), list(map(str, range(54, 4, -1))))

    async def test_desktop_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "projects.json").write_text('{"projects":{}}')
            origin = "https://example.org"
            secret = "private" * 6 + "X"
            app = build_app(state, 47645, origin, plugins=[], nonce="nonce",
                            auth_mode="secret-url", secret_token=secret)
            controller = ServiceController(state)
            controller._service = SimpleNamespace(config=SimpleNamespace(app=app))
            api = DesktopBridgeApi(state, controller=controller)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin,
                headers={"accept": "application/json, text/event-stream"},
            ) as client:
                await client.get("/healthz")
                await client.post("/mcp/wrong-secret?key=private")
                await client.post("/token", data={"code": "private"})
                url = "/mcp/" + secret
                await client.post(url, json={"jsonrpc": "2.0", "method": "private", "id": 1})
                reply = await client.post(url, json={
                    "jsonrpc": "2.0", "method": "tools/list", "id": 2, "params": {},
                })
                self.assertIn("tools", reply.json()["result"])
                rows = api.get_desktop_info()["diagnostics"]
                self.assertEqual(len(rows), 4)
                self.assertIn("200 tools/list", rows[0])
                self.assertIn("/token", rows[2])
                self.assertIn("404", rows[3])
                self.assertNotIn("private", str(rows))
                self.assertNotIn("wrong-secret", str(rows))
