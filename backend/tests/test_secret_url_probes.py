import asyncio
from contextlib import asynccontextmanager
import tempfile
import unittest
from pathlib import Path

import httpx

from gemini_bridge.control_store import Store, client_connected, pending_connection_names
from gemini_bridge.owner_auth import secret_connection_id
from gemini_bridge.service import build_app


class SecretUrlProbeTests(unittest.IsolatedAsyncioTestCase):
    origin = "https://bridge.example.org"
    secret = "test" * 10 + "abc"
    path = "/mcp/" + secret

    @asynccontextmanager
    async def client_for(self, mode, state=None):
        state = state or Path(self.enterContext(tempfile.TemporaryDirectory()))
        (state / "projects.json").write_text('{"projects":{}}', encoding="utf-8")
        app = build_app(state, 47646, self.origin, nonce="test", plugins=[],
                        auth_mode=mode, secret_token=self.secret if mode == "secret-url" else None)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=self.origin,
        ) as client:
            yield app, client

    async def test_only_successful_rpc_confirms_each_run_and_prompts_once(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cid = secret_connection_id(self.secret)
        headers = {"Accept": "application/json, text/event-stream"}
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

        for run in range(2):
            async with self.client_for("secret-url", state) as (_, client):
                store = Store(state / "control.sqlite3")
                await client.get(self.path)
                await client.head(self.path)
                await client.post(self.path[:-1], headers=headers, json=rpc)
                await client.post(self.path, headers={**headers, "Origin": "null"}, json=rpc)
                await client.post(self.path, headers=headers, content=b"{")
                await client.post(self.path, headers=headers, json={
                    "jsonrpc": "2.0", "method": "notifications/initialized",
                })
                error = await client.post(self.path, headers=headers, json={**rpc, "method": "unknown"})
                self.assertIn("error", error.json())
                self.assertFalse(client_connected(state, self.origin))
                self.assertEqual(store.dashboard(self.origin)["connections"], [])
                self.assertEqual(pending_connection_names(state, self.origin), {})

                for result in await asyncio.gather(*(
                    client.post(self.path, headers=headers, json=rpc) for _ in range(2)
                )):
                    self.assertIn("result", result.json())
                self.assertTrue(client_connected(state, self.origin))
                connections = store.dashboard(self.origin)["connections"]
                self.assertEqual([link["id"] for link in connections], [cid])
                self.assertEqual(list(pending_connection_names(state, self.origin)), [] if run else [cid])
                if not run:
                    store.set_connection_name(self.origin, cid, "Office")
                else:
                    self.assertEqual(connections[0]["label"], "Office")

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
