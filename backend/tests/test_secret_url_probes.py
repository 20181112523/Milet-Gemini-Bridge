import asyncio
from contextlib import asynccontextmanager
import tempfile
import unittest
from pathlib import Path

import httpx

from gemini_bridge.service import build_app


class SecretUrlProbeTests(unittest.IsolatedAsyncioTestCase):
    origin = "https://bridge.example.org"
    secret = "test" * 10 + "abc"
    path = "/mcp/" + secret

    @asynccontextmanager
    async def client_for(self, mode):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (state / "projects.json").write_text('{"projects":{}}', encoding="utf-8")
        app = build_app(state, 47646, self.origin, nonce="test", plugins=[],
                        auth_mode=mode, secret_token=self.secret if mode == "secret-url" else None)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=self.origin,
        ) as client:
            yield app, client

    async def test_link_probes_before_and_after_handshake(self):
        async with self.client_for("secret-url") as (_, client):
            headers = {"Accept": "application/json, text/event-stream"}
            for method, params in [
                ("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                "clientInfo": {"name": "test", "version": "1"}}),
                ("tools/list", {}),
            ]:
                response = await client.head(self.path, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, b"")
                self.assertEqual(response.headers["cache-control"], "no-store")
                result = await client.post(self.path, headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                })
                self.assertIn("result", result.json())
            for accept in ("*/*", "text/html", "application/json"):
                response = await client.get(self.path, headers={"Accept": accept})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text, "ready")
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["vary"], "Accept")
            self.assertEqual((await client.head(self.path)).status_code, 200)

    async def test_probe_security(self):
        async with self.client_for("secret-url") as (_, client):
            for method in ("HEAD", "GET"):
                for path in ("/mcp", "/mcp/", self.path[:-1], self.path + "/extra"):
                    self.assertEqual((await client.request(method, path)).status_code, 404)
                for headers, expected in [({"Host": "other.example.org"}, 421), ({"Origin": "null"}, 403)]:
                    response = await client.request(method, self.path, headers=headers)
                    self.assertEqual(response.status_code, expected)

    async def test_oauth_still_challenges_probes(self):
        async with self.client_for("oauth") as (_, client):
            for method in ("HEAD", "GET"):
                response = await client.request(method, "/mcp")
                self.assertEqual(response.status_code, 401)
                self.assertIn("bearer", response.headers["www-authenticate"].lower())

    async def test_event_stream_is_not_a_probe(self):
        async with self.client_for("secret-url") as (app, _):
            # Disconnect after headers so the test never buffers an unbounded SSE stream.
            started = asyncio.Event()
            headers = {}

            first = True

            async def receive():
                nonlocal first
                if first:
                    first = False
                    return {'type': 'http.request', 'body': b''}
                await started.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    headers.update(message["headers"])
                    started.set()

            scope = {
                "type": "http", "method": "GET", "path": self.path, "query_string": b"",
                "scheme": "https", "http_version": "1.1",
                "headers": [(b"host", b"bridge.example.org"),
                            (b"accept", b"application/json, text/event-stream")],
            }
            async with asyncio.timeout(5):
                await app(scope, receive, send)
            self.assertIn(b"text/event-stream", headers[b"content-type"])
