import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path

import httpx
from starlette.testclient import TestClient

from relay.app import RelayConfig, create_app
from relay.store import RelayStore


class _InMemoryWebSocket:
    """Minimal WebSocket double running on the same asyncio loop as httpx ASGITransport."""

    def __init__(self, headers: dict[str, str]):
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.accepted = False
        self.closed = False
        self.to_server: asyncio.Queue[str | None] = asyncio.Queue()
        self.to_client: asyncio.Queue[str] = asyncio.Queue()

    async def accept(self):
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed = True
        await self.to_server.put(None)

    async def send_text(self, data: str):
        await self.to_client.put(data)

    async def receive_text(self) -> str:
        item = await self.to_server.get()
        if item is None:
            from starlette.websockets import WebSocketDisconnect

            raise WebSocketDisconnect(code=1000)
        return item


class RelayServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RelayStore(Path(self.tmp.name) / "relay.sqlite3")
        self.cfg = RelayConfig(
            base_domain="localhost:8080",
            db_path=str(Path(self.tmp.name) / "relay.sqlite3"),
            admin_secret="secret-admin",
            rpm_limit=10,
            daily_bytes_limit=1024,
            max_req_bytes=512,
            max_resp_bytes=512,
            public_scheme="http",
        )
        self.app = create_app(self.cfg, self.store)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_store_keeps_fixed_slug_and_rotates_token(self):
        u1 = self.store.upsert_google_user("sub-1", "a@example.com")
        u2 = self.store.upsert_google_user("sub-1", "a@example.com")
        self.assertEqual(u1["slug"], u2["slug"])
        self.assertNotEqual(u1["token"], u2["token"])
        self.assertIsNone(self.store.authenticate_token(u1["token"]))
        self.assertEqual(self.store.authenticate_token(u2["token"])["slug"], u1["slug"])

    def test_whitelist_offline_and_pages(self):
        self.assertEqual(self.client.get("/privacy").status_code, 200)
        self.assertEqual(self.client.get("/terms").status_code, 200)
        self.assertEqual(self.client.get("/secret-file", headers={"x-relay-slug": "abcdefghij"}).status_code, 404)
        self.assertEqual(self.client.post("/mcp", headers={"x-relay-slug": "abcdefghij"}, content=b"{}").status_code, 503)

    def test_live_websocket_proxy_quota_and_admin_ban(self):
        user = self.store.upsert_google_user("sub-2", "b@example.com")
        slug = user["slug"]
        token = user["token"]

        ws_route = next(r for r in self.app.routes if getattr(r, "path", None) == "/ws/tunnel")

        async def scenario():
            ws = _InMemoryWebSocket({"authorization": f"Bearer {token}"})
            ws_task = asyncio.create_task(ws_route.endpoint(ws))
            ready = json.loads(await asyncio.wait_for(ws.to_client.get(), timeout=3))
            self.assertEqual(ready["type"], "ready")
            self.assertEqual(ready["slug"], slug)

            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8080") as ac:
                http_task = asyncio.create_task(
                    ac.post(
                        "/mcp",
                        headers={"x-relay-slug": slug, "Content-Type": "application/json"},
                        content=b'{"jsonrpc":"2.0"}',
                    )
                )
                req_msg = json.loads(await asyncio.wait_for(ws.to_client.get(), timeout=3))
                self.assertEqual(req_msg["type"], "req")
                self.assertEqual(req_msg["path"], "/mcp")

                await ws.to_server.put(
                    json.dumps(
                        {
                            "type": "res_start",
                            "id": req_msg["id"],
                            "status": 200,
                            "headers": [["content-type", "application/json"]],
                        }
                    )
                )
                await ws.to_server.put(
                    json.dumps(
                        {
                            "type": "res_chunk",
                            "id": req_msg["id"],
                            "data": base64.b64encode(b'{"ok":true}').decode("ascii"),
                        }
                    )
                )
                await ws.to_server.put(json.dumps({"type": "res_end", "id": req_msg["id"]}))

                resp = await asyncio.wait_for(http_task, timeout=3)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.content, b'{"ok":true}')

                usage = await ac.get("/admin/usage", headers={"Authorization": "Bearer secret-admin"})
                self.assertEqual(usage.status_code, 200)
                self.assertEqual(usage.json()["activeTunnels"], 1)

                ban = await ac.post(
                    "/admin/ban",
                    headers={"Authorization": "Bearer secret-admin"},
                    json={"slug": slug, "banned": True},
                )
                self.assertEqual(ban.status_code, 200)
                self.assertTrue(ban.json()["banned"])
                await asyncio.wait_for(ws_task, timeout=3)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
