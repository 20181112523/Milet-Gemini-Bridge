"""Built-in WebSocket client for Gemini Bridge Fixed-URL Relay."""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import logging
import secrets
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

log = logging.getLogger(__name__)


def _ws_url(relay_base_url: str) -> str:
    raw = relay_base_url.strip().rstrip("/")
    if not raw:
        raise ValueError("Relay URL is required.")
    if raw.startswith("https://"):
        return "wss://" + raw[len("https://") :] + "/ws/tunnel"
    if raw.startswith("http://"):
        return "ws://" + raw[len("http://") :] + "/ws/tunnel"
    if raw.startswith(("wss://", "ws://")):
        return raw if raw.endswith("/ws/tunnel") else raw + "/ws/tunnel"
    return f"wss://{raw}/ws/tunnel"


def _http_base_url(relay_base_url: str) -> str:
    raw = relay_base_url.strip().rstrip("/")
    if not raw:
        raise ValueError("Relay URL is required.")
    if raw.startswith(("https://", "http://")):
        return raw
    if raw.startswith("wss://"):
        return "https://" + raw[len("wss://") :].removesuffix("/ws/tunnel")
    if raw.startswith("ws://"):
        return "http://" + raw[len("ws://") :].removesuffix("/ws/tunnel")
    return f"https://{raw}"


class RelayTunnelHandle:
    """Process-compatible handle for the background WebSocket relay client."""

    def __init__(self, relay_url: str, relay_token: str, local_port: int):
        self.relay_url = _ws_url(relay_url)
        self.relay_token = relay_token.strip()
        self.local_port = int(local_port)
        self.origin: str = ""
        self.error: str = ""
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._exit_code: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run_thread, name="GeminiRelayTunnel", daemon=True)
        self._thread.start()

    def wait_ready(self, timeout: float = 20.0, stop_event: threading.Event | None = None) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._ready_event.is_set():
                if self.origin:
                    return self.origin
                raise RuntimeError(self.error or "Relay tunnel failed to connect.")
            if stop_event is not None and stop_event.is_set():
                self.terminate()
                raise RuntimeError("Relay startup cancelled.")
            if self._exit_code is not None:
                raise RuntimeError(self.error or "Relay tunnel exited unexpectedly.")
            time.sleep(0.05)
        self.terminate()
        raise RuntimeError("Timed out connecting to relay server.")

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self._stop_event.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(lambda: None)

    def kill(self) -> None:
        self.terminate()

    def wait(self, timeout: float | None = None) -> int:
        self._thread.join(timeout=timeout)
        return 0 if self._exit_code is None else self._exit_code

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
            if self._exit_code is None:
                self._exit_code = 0
        except Exception as exc:
            self.error = str(exc)
            self._exit_code = 1
        finally:
            self._ready_event.set()
            try:
                loop.close()
            except Exception:
                pass

    async def _serve(self) -> None:
        try:
            from websockets.asyncio.client import connect as ws_connect
        except ImportError as exc:
            raise RuntimeError("websockets package is required for built-in relay mode.") from exc

        headers = {"Authorization": f"Bearer {self.relay_token}"}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.local_port}",
            timeout=httpx.Timeout(120.0, connect=10.0),
        ) as http_client:
            async with ws_connect(
                self.relay_url,
                additional_headers=headers,
                ping_interval=25,
                ping_timeout=20,
                max_size=4 * 1024 * 1024,
            ) as ws:
                send_lock = asyncio.Lock()

                async def send_json(payload: dict) -> None:
                    async with send_lock:
                        await ws.send(json.dumps(payload, separators=(",", ":")))

                async def handle_req(msg: dict) -> None:
                    req_id = msg.get("id")
                    method = str(msg.get("method") or "GET").upper()
                    path = str(msg.get("path") or "/")
                    query = str(msg.get("query") or "")
                    target = f"{path}?{query}" if query else path
                    req_headers = {
                        str(k): str(v) for k, v in (msg.get("headers") or [])
                    }
                    body_b64 = msg.get("body") or ""
                    body = base64.b64decode(body_b64) if body_b64 else b""
                    try:
                        async with http_client.stream(
                            method,
                            target,
                            headers=req_headers,
                            content=body if body else None,
                        ) as resp:
                            await send_json(
                                {
                                    "type": "res_start",
                                    "id": req_id,
                                    "status": resp.status_code,
                                    "headers": list(resp.headers.items()),
                                }
                            )
                            async for chunk in resp.aiter_bytes():
                                if self._stop_event.is_set():
                                    break
                                if chunk:
                                    await send_json(
                                        {
                                            "type": "res_chunk",
                                            "id": req_id,
                                            "data": base64.b64encode(chunk).decode("ascii"),
                                        }
                                    )
                            await send_json({"type": "res_end", "id": req_id})
                    except Exception as exc:
                        try:
                            await send_json({"type": "res_error", "id": req_id, "error": str(exc)})
                        except Exception:
                            pass

                tasks: set[asyncio.Task] = set()
                try:
                    while not self._stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        except asyncio.TimeoutError:
                            continue
                        if not isinstance(raw, str):
                            continue
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "ready":
                            self.origin = str(msg.get("origin") or "").rstrip("/")
                            self._ready_event.set()
                        elif mtype == "req":
                            task = asyncio.create_task(handle_req(msg))
                            tasks.add(task)
                            task.add_done_callback(tasks.discard)
                finally:
                    for t in list(tasks):
                        t.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)


def start_relay_tunnel(
    relay_url: str,
    relay_token: str,
    local_port: int,
    *,
    stop_event: threading.Event | None = None,
    timeout: float = 20.0,
) -> tuple[str, RelayTunnelHandle]:
    """Start the built-in WebSocket relay tunnel and return (origin, handle)."""
    handle = RelayTunnelHandle(relay_url, relay_token, local_port)
    origin = handle.wait_ready(timeout=timeout, stop_event=stop_event)
    return origin, handle


def start_relay_browser_login(relay_base_url: str, on_credentials) -> dict:
    """Open the relay Google Sign-In page and capture the token on a one-shot loopback callback."""
    import webbrowser

    base = _http_base_url(relay_base_url)
    nonce = secrets.token_urlsafe(16)
    done = threading.Event()

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path != "/relay-callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = parse_qs(parsed.query)
            state = (qs.get("state") or [""])[0]
            token = (qs.get("token") or [""])[0]
            origin = (qs.get("origin") or [""])[0]
            slug = (qs.get("slug") or [""])[0]
            if state != nonce or not token.startswith("gbr_") or not origin:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Invalid relay login callback.")
                return
            try:
                on_credentials(base, token, origin, slug)
            except Exception:
                log.exception("Failed saving relay credentials")
            done.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                (
                    "<!doctype html><html><meta charset='utf-8'><body style='font-family:sans-serif;"
                    "background:#0d1017;color:#eef1f7;display:flex;align-items:center;justify-content:center;"
                    "height:100vh;margin:0'><div style='text-align:center'><h2>已连接固定中转</h2>"
                    "<p>固定地址已自动保存回 Gemini Bridge，你可以关闭此标签页。</p></div></body></html>"
                ).encode("utf-8")
            )

    server = http.server.HTTPServer(("127.0.0.1", 0), CallbackHandler)
    server.timeout = 0.5
    port = server.server_address[1]

    def wait_once():
        deadline = time.monotonic() + 300.0
        try:
            while not done.is_set() and time.monotonic() < deadline:
                server.handle_request()
        finally:
            server.server_close()

    threading.Thread(target=wait_once, name="GeminiRelayLogin", daemon=True).start()
    login_url = f"{base}/?{urlencode({'local_port': port, 'local_state': nonce})}"
    webbrowser.open(login_url)
    return {"ok": True, "loginUrl": login_url}
