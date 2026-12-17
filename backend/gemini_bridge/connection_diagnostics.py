"""Bounded, process-local connection trace for the desktop companion."""

import json
import threading
import time
from collections import deque


class ConnectionTrace:
    def __init__(self):
        self._rows = deque(maxlen=50)
        self._lock = threading.Lock()

    def record(self, line):
        with self._lock:
            self._rows.appendleft(line)

    def snapshot(self):
        with self._lock:
            return list(self._rows)


def _route(path):
    if path in ("/mcp", "/mcp/"):
        return path
    if path.startswith("/mcp/"):
        return "/mcp/***" + ("/" if path.endswith("/") else "")
    if path.startswith("/.well-known/oauth-"):
        return "OAuth discovery"
    if path in ("/register", "/token", "/authorize", "/revoke", "/owner"):
        return path
    if path.startswith("/owner/"):
        return "/owner/***"
    return None


def _rpc(body):
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return ""
    method = data.get("method") if isinstance(data, dict) else None
    if method in ("initialize", "notifications/initialized", "tools/list", "tools/call",
                  "ping", "prompts/list", "resources/list"):
        return method
    return ""


class TraceMiddleware:
    def __init__(self, app, trace):
        self.app = app
        self.trace = trace

    async def __call__(self, scope, receive, send):
        route = _route(scope["path"]) if scope["type"] == "http" else None
        if not route:
            return await self.app(scope, receive, send)
        verb = scope["method"]
        if verb not in ("GET", "HEAD", "POST", "OPTIONS", "DELETE", "PUT", "PATCH"):
            verb = "OTHER"
        start = time.monotonic()
        timestamp = time.strftime("%H:%M:%S")
        # Observe only frames already requested by the app. Never consume a
        # rejected request or buffer OAuth forms, responses or large uploads.
        body = bytearray() if verb == "POST" and route.startswith("/mcp") else None
        rpc = ""
        status = None

        async def observe_receive():
            nonlocal body, rpc
            frame = await receive()
            if body is not None and frame["type"] == "http.request":
                chunk = frame.get("body", b"")
                if len(body) + len(chunk) > 8192:
                    body = None
                else:
                    body.extend(chunk)
                    if not frame.get("more_body"):
                        rpc = _rpc(body)
                        body = None
            return frame

        def record(code):
            elapsed = round((time.monotonic() - start) * 1000)
            hint = {307: "redirect", 401: "auth", 403: "check Origin", 404: "check path",
                    406: "check Accept", 415: "check Content-Type", 421: "check Host"}.get(code, "")
            self.trace.record(" ".join(filter(None, (
                timestamp, verb, route, str(code), rpc, f"{elapsed}ms", hint,
            ))))

        async def observe_send(frame):
            nonlocal status
            if frame["type"] == "http.response.start":
                status = frame["status"]
                record(status)
            await send(frame)

        try:
            await self.app(scope, observe_receive, observe_send)
        finally:
            if status is None:
                record("no-response")
