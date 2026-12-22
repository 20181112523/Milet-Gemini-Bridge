"""Gemini Bridge Fixed-URL Relay Server.

Provides:
- Google OAuth 2.0 sign-in (with optional Cloudflare Turnstile) to issue a
  permanent subdomain (`https://<slug>.<RELAY_BASE_DOMAIN>/mcp`) + relay token.
- Single-connection-per-user WebSocket reverse proxy (`/ws/tunnel`) supporting
  streaming HTTP / SSE responses for MCP StreamableHTTP.
- Strict MCP/OAuth path whitelist, per-user RPM throttling, request/response
  size limits, and daily byte quotas to prevent script abuse.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import AsyncIterator
from urllib.parse import urlencode

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .store import RelayStore

log = logging.getLogger("gemini_bridge_relay")

ALLOWED_PATH_RE = re.compile(
    r"^(/mcp(?:/[A-Za-z0-9_-]{16,128})?|/\.well-known/[A-Za-z0-9._/-]+|/oauth/[A-Za-z0-9._/-]+|/owner/[A-Za-z0-9_-]{16,128}|/upload/[A-Za-z0-9_-]{16,128}|/download/[A-Za-z0-9_-]{16,128}|/authorize|/token|/register|/revoke|/healthz)$"
)
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)


@dataclass
class RelayConfig:
    base_domain: str
    wildcard_domain: str = ""
    db_path: str = "data/relay.sqlite3"
    google_client_id: str = ""
    google_client_secret: str = ""
    turnstile_site_key: str = ""
    turnstile_secret_key: str = ""
    admin_secret: str = ""
    rpm_limit: int = 120
    daily_bytes_limit: int = 1024 * 1024 * 1024 * 1024  # 1 TB / day / user
    max_req_bytes: int = 2 * 1024 * 1024  # 2 MB
    max_resp_bytes: int = 10 * 1024 * 1024  # 10 MB
    req_timeout_s: float = 120.0
    public_scheme: str = "https"

    @classmethod
    def from_env(cls) -> "RelayConfig":
        base_domain = os.environ.get("RELAY_BASE_DOMAIN", "localhost:8080").strip().lower()
        return cls(
            base_domain=base_domain,
            wildcard_domain=os.environ.get("RELAY_WILDCARD_DOMAIN", "").strip().lower(),
            db_path=os.environ.get("RELAY_DB_PATH", "data/relay.sqlite3"),
            google_client_id=os.environ.get("GOOGLE_CLIENT_ID", "").strip(),
            google_client_secret=os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
            turnstile_site_key=os.environ.get("TURNSTILE_SITE_KEY", "").strip(),
            turnstile_secret_key=os.environ.get("TURNSTILE_SECRET_KEY", "").strip(),
            admin_secret=os.environ.get("RELAY_ADMIN_SECRET", "").strip(),
            rpm_limit=int(os.environ.get("RELAY_RPM_LIMIT", "120")),
            daily_bytes_limit=int(os.environ.get("RELAY_DAILY_MB", "1048576")) * 1024 * 1024,
            max_req_bytes=int(os.environ.get("RELAY_MAX_REQ_BYTES", str(2 * 1024 * 1024))),
            max_resp_bytes=int(os.environ.get("RELAY_MAX_RESP_BYTES", str(10 * 1024 * 1024))),
            public_scheme=os.environ.get("RELAY_PUBLIC_SCHEME", "https").strip().lower(),
        )


@dataclass
class PendingRequest:
    head_future: asyncio.Future
    chunks: asyncio.Queue = field(default_factory=asyncio.Queue)
    bytes_out: int = 0
    done: bool = False

    def resolve_head(self, value) -> None:
        loop = self.head_future.get_loop()
        def _set():
            if not self.head_future.done():
                self.head_future.set_result(value)
        loop.call_soon_threadsafe(_set)

    def fail_head(self, exc: Exception) -> None:
        loop = self.head_future.get_loop()
        def _set():
            if not self.head_future.done():
                self.head_future.set_exception(exc)
        loop.call_soon_threadsafe(_set)

    def push_chunk(self, chunk: bytes | None) -> None:
        loop = self.head_future.get_loop()
        loop.call_soon_threadsafe(self.chunks.put_nowait, chunk)


@dataclass
class TunnelSession:
    slug: str
    ws: WebSocket
    pending: dict[str, PendingRequest] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_json(self, payload: dict) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(payload, separators=(",", ":")))

    def fail_all(self, reason: str) -> None:
        for req in list(self.pending.values()):
            req.fail_head(RuntimeError(reason))
            if not req.done:
                req.done = True
                req.push_chunk(None)
        self.pending.clear()


class SlidingRateLimiter:
    def __init__(self, rpm: int):
        self.rpm = rpm
        self._hits: dict[str, collections.deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self._hits.setdefault(key, collections.deque())
        cutoff = now - 60.0
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= self.rpm:
            return False
        q.append(now)
        return True


def _page_shell(title: str, body_html: str) -> HTMLResponse:
    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{ color-scheme: dark light; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #0d1017; color: #eef1f7; min-height: 100vh;
    display: flex; align-items: center; justify-content: center; padding: 24px;
  }}
  .card {{
    width: 100%; max-width: 520px; background: #151924; border: 1px solid #272d3d;
    border-radius: 16px; padding: 28px; box-shadow: 0 20px 60px rgba(0,0,0,.45);
  }}
  h1 {{ margin: 0 0 10px; font-size: 20px; font-weight: 650; }}
  p {{ margin: 0 0 14px; color: #b2bac9; line-height: 1.6; font-size: 14px; }}
  .btn {{
    display: inline-flex; align-items: center; justify-content: center; gap: 8px;
    background: #3b71f3; color: #fff; border: 0; border-radius: 10px; padding: 11px 18px;
    font-size: 14px; font-weight: 600; cursor: pointer; text-decoration: none;
  }}
  .btn:hover {{ background: #4d80f7; }}
  .code-box {{
    display: flex; align-items: center; gap: 8px; background: #0d1017;
    border: 1px solid #2a3142; border-radius: 10px; padding: 10px 12px; margin: 10px 0 16px;
  }}
  code {{ flex: 1; font-size: 12.5px; word-break: break-all; color: #9cc0ff; }}
  .copy-btn {{
    background: #232a3b; color: #eef1f7; border: 1px solid #353e54; border-radius: 8px;
    padding: 6px 10px; font-size: 12px; cursor: pointer; flex: none;
  }}
  .foot {{ margin-top: 20px; font-size: 12px; color: #7e879a; display: flex; gap: 14px; }}
  .foot a {{ color: #95a2bd; text-decoration: none; }}
</style>
</head>
<body>
  <main class="card">{body_html}</main>
</body>
</html>"""
    return HTMLResponse(doc)


def create_app(config: RelayConfig | None = None, store: RelayStore | None = None) -> Starlette:
    cfg = config or RelayConfig.from_env()
    db = store or RelayStore(cfg.db_path)
    tunnels: dict[str, TunnelSession] = {}
    limiter = SlidingRateLimiter(cfg.rpm_limit)
    oauth_states: dict[str, dict] = {}

    wildcard_base = (cfg.wildcard_domain or cfg.base_domain).split(":", 1)[0].strip().lower()
    use_u_prefix = bool(cfg.wildcard_domain and wildcard_base != cfg.base_domain.split(":", 1)[0].strip().lower())

    def _extract_subdomain(request: Request) -> str | None:
        override = request.headers.get("x-relay-slug", "").strip().lower()
        if override and cfg.base_domain.startswith("localhost"):
            return override
        host = (request.headers.get("host") or "").split(":", 1)[0].strip().lower()
        base_host = cfg.base_domain.split(":", 1)[0].strip().lower()
        if host == base_host:
            return None
        suffix = "." + wildcard_base
        if host.endswith(suffix) and len(host) > len(suffix):
            sub = host[: -len(suffix)]
            if use_u_prefix:
                if sub.startswith("u-") and re.fullmatch(r"[a-z0-9]{6,24}", sub[2:]):
                    return sub[2:]
                return None
            if re.fullmatch(r"[a-z0-9]{6,24}", sub):
                return sub
        return None

    def _public_origin(slug: str) -> str:
        if use_u_prefix:
            return f"{cfg.public_scheme}://u-{slug}.{cfg.wildcard_domain}"
        return f"{cfg.public_scheme}://{slug}.{cfg.base_domain}"

    async def _verify_turnstile(token: str, remote_ip: str | None) -> bool:
        if not cfg.turnstile_secret_key:
            return True
        if not token:
            return False
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data={
                    "secret": cfg.turnstile_secret_key,
                    "response": token,
                    "remoteip": remote_ip or "",
                },
            )
            data = resp.json()
            return bool(data.get("success"))

    async def handle_home(request: Request):
        slug = _extract_subdomain(request)
        if slug is not None:
            return await handle_proxy(request, slug)
        local_port = request.query_params.get("local_port", "")
        local_state = request.query_params.get("local_state", "")
        turnstile_html = ""
        if cfg.turnstile_site_key:
            turnstile_html = (
                '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>'
                f'<div class="cf-turnstile" data-sitekey="{html.escape(cfg.turnstile_site_key)}" '
                'style="margin:12px 0;"></div>'
            )
        hidden_inputs = ""
        if local_port.isdigit() and 1024 <= int(local_port) <= 65535:
            hidden_inputs += f'<input type="hidden" name="local_port" value="{local_port}">'
        if local_state and re.fullmatch(r"[A-Za-z0-9_-]{8,128}", local_state):
            hidden_inputs += f'<input type="hidden" name="local_state" value="{html.escape(local_state)}">'

        body = f"""
        <h1>Gemini Bridge 免费固定中转</h1>
        <p>登录 Google 账号即可免费获得一个<strong>永久固定</strong>的 MCP HTTPS 地址，告别临时隧道每次重启失效。</p>
        <div style="background:#0d1017;border:1px solid #262d3f;border-radius:10px;padding:12px 14px;margin:12px 0 18px;font-size:12.5px;line-height:1.65;color:#b2bac9;">
          <div style="color:#eef1f7;font-weight:600;margin-bottom:6px;">为什么需要登录 &amp; 使用条款摘要</div>
          <div>• <strong>仅用于防滥用</strong>：验证真实用户并为您绑定固定子域名，防止脚本刷量占用公共中转带宽。</div>
          <div>• <strong>不收集隐私内容</strong>：仅读取 Google 唯一 ID 与邮箱；<strong>绝不记录、不存储、不分析</strong>任何 MCP 请求、对话记录或本地代码。</div>
          <div>• <strong>合理使用与免责</strong>：仅限 Gemini Bridge 正常个人 MCP 使用，禁止用于通用代理或脚本刷量；违规账号将被封禁。如需零第三方经手，可随时切回 Cloudflare / Tailscale 或自行部署开源 <code>relay/</code> 服务。</div>
        </div>
        <form method="post" action="/auth/google">
          {hidden_inputs}
          {turnstile_html}
          <button class="btn" type="submit">同意条款并使用 Google 账号登录</button>
        </form>
        <div class="foot">
          <a href="/privacy">完整隐私政策</a>
          <a href="/terms">完整服务条款</a>
        </div>
        """
        return _page_shell("Gemini Bridge Relay", body)

    async def handle_google_start(request: Request):
        if not cfg.google_client_id or not cfg.google_client_secret:
            return PlainTextResponse("Google OAuth is not configured on this relay.", status_code=503)
        form = await request.form() if request.method == "POST" else request.query_params
        turnstile_token = str(form.get("cf-turnstile-response") or "")
        remote_ip = request.client.host if request.client else None
        if not await _verify_turnstile(turnstile_token, remote_ip):
            return _page_shell("人机验证失败", "<h1>人机验证未通过</h1><p>请返回上一页重试。</p><a class='btn' href='/'>返回</a>")

        # Prune expired states (>10 min)
        now = time.time()
        for k in [k for k, v in oauth_states.items() if now - v["ts"] > 600]:
            oauth_states.pop(k, None)

        state = secrets.token_urlsafe(24)
        local_port = str(form.get("local_port") or "")
        local_state = str(form.get("local_state") or "")
        oauth_states[state] = {
            "ts": now,
            "local_port": int(local_port) if local_port.isdigit() and 1024 <= int(local_port) <= 65535 else None,
            "local_state": local_state if re.fullmatch(r"[A-Za-z0-9_-]{8,128}", local_state) else "",
        }
        redirect_uri = f"{cfg.public_scheme}://{cfg.base_domain}/auth/google/callback"
        params = urlencode(
            {
                "client_id": cfg.google_client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "prompt": "select_account",
            }
        )
        return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}", status_code=302)

    async def handle_google_callback(request: Request):
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        meta = oauth_states.pop(state, None)
        if not meta or not code:
            return _page_shell("登录已过期", "<h1>登录状态无效或已过期</h1><p>请重新发起 Google 登录。</p><a class='btn' href='/'>重试</a>")

        redirect_uri = f"{cfg.public_scheme}://{cfg.base_domain}/auth/google/callback"
        async with httpx.AsyncClient(timeout=15.0) as client:
            tok_resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": cfg.google_client_id,
                    "client_secret": cfg.google_client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
            if tok_resp.status_code != 200:
                return _page_shell("登录失败", "<h1>Google 授权验证失败</h1><p>请重试。</p><a class='btn' href='/'>返回</a>")
            access_token = tok_resp.json().get("access_token")
            ui_resp = await client.get(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if ui_resp.status_code != 200:
                return _page_shell("登录失败", "<h1>无法获取 Google 账号信息</h1><a class='btn' href='/'>返回</a>")
            info = ui_resp.json()

        google_sub = str(info.get("sub") or "")
        email = str(info.get("email") or "")
        if not google_sub or not email:
            return _page_shell("登录失败", "<h1>账号信息不完整</h1><a class='btn' href='/'>返回</a>")

        user = db.upsert_google_user(google_sub, email)
        if user.get("banned"):
            return _page_shell("账号受限", "<h1>该账号已被暂停使用中转服务</h1><p>如有疑问请联系管理员。</p>")

        origin = _public_origin(user["slug"])
        mcp_url = f"{origin}/mcp"
        token = user["token"]

        if meta.get("local_port"):
            cb_params = urlencode(
                {
                    "token": token,
                    "slug": user["slug"],
                    "origin": origin,
                    "state": meta.get("local_state") or "",
                }
            )
            return RedirectResponse(
                f"http://127.0.0.1:{meta['local_port']}/relay-callback?{cb_params}",
                status_code=302,
            )

        body = f"""
        <h1>固定中转已就绪</h1>
        <p>已为 <strong>{html.escape(email)}</strong> 分配永久固定 MCP 地址：</p>
        <div class="code-box">
          <code id="mcp">{html.escape(mcp_url)}</code>
          <button class="copy-btn" onclick="navigator.clipboard.writeText(document.getElementById('mcp').textContent);this.textContent='已复制'">复制</button>
        </div>
        <p>请将下方<strong>中转密钥</strong>粘贴到 Gemini Bridge 桌面端的「固定中转」设置中（请勿泄露给他人）：</p>
        <div class="code-box">
          <code id="tok">{html.escape(token)}</code>
          <button class="copy-btn" onclick="navigator.clipboard.writeText(document.getElementById('tok').textContent);this.textContent='已复制'">复制</button>
        </div>
        <div class="foot">
          <a href="/privacy">隐私政策</a>
          <a href="/terms">服务条款</a>
        </div>
        """
        return _page_shell("Gemini Bridge Relay - 登录成功", body)

    async def handle_privacy(_request: Request):
        body = """
        <h1>隐私政策（Privacy Policy）</h1>
        <p><strong>Gemini Bridge</strong> 是一款开源软件，核心 MCP 工具与本地审批完全运行在您自己的电脑上。本中转服务（<code>relay.gemini-bridge.bar</code>）仅作为可选的免费固定 HTTPS 转发通道，用于解决临时隧道地址频繁变化的问题。</p>
        <p><strong>1. 我们收集什么</strong><br>
        仅在您主动使用 Google 登录时，读取您的 Google 唯一标识（<code>sub</code>）与邮箱，用于分配永久固定子域名及防滥用配额管理；此外仅按天记录汇总的请求次数与流量字节数。</p>
        <p><strong>2. 我们绝不收集什么</strong><br>
        我们<strong>绝不存储、不记录、不分析、不向任何第三方共享</strong>经由中转转发的 MCP 请求内容、您的对话记录、本地代码、文件路径或审批决策。</p>
        <p><strong>3. 传输透明度与自主替代方案</strong><br>
        作为 HTTPS 反向代理，中转节点会在内存中即时转发请求并立即丢弃，不落盘。如果您对零第三方经手有更高要求，可随时在客户端切换为 Cloudflare 隧道、Tailscale Funnel、自带 HTTPS 反代，或直接拉取本开源仓库中的 <code>relay/</code> 目录自行部署。</p>
        <p><a class="btn" href="/">返回首页</a></p>
        """
        return _page_shell("隐私政策 - Gemini Bridge Relay", body)

    async def handle_terms(_request: Request):
        body = """
        <h1>服务条款（Terms of Service）</h1>
        <p>使用本免费固定中转服务即表示您同意以下条款：</p>
        <p><strong>1. 合理使用范围</strong><br>
        本服务仅供 Gemini Bridge 合法个人 MCP 连接使用。中转仅放行 MCP 与 OAuth 必需路径，禁止用于通用内网穿透、建站、文件分发、代理转发或任何自动化脚本刷量行为。</p>
        <p><strong>2. 配额与滥用处置</strong><br>
        为保障所有正常用户的稳定性，每个账号均设有速率限制与流量配额；如发现异常刷量或违规用途，管理员有权在不事先通知的情况下暂停或封禁对应账号。</p>
        <p><strong>3. 免责声明</strong><br>
        本中转作为开源项目的免费配套设施按“现状（AS IS）”提供，不保证 100% 永不中断；因网络波动、第三方服务变更或个人密钥泄露造成的损失由用户自行承担，请妥善保管您的中转密钥。</p>
        <p><a class="btn" href="/">返回首页</a></p>
        """
        return _page_shell("服务条款 - Gemini Bridge Relay", body)

    async def handle_ws_tunnel(ws: WebSocket):
        auth = ws.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        user = db.authenticate_token(token)
        if not user or user["banned"]:
            await ws.close(code=4401, reason="Unauthorized or banned")
            return
        await ws.accept()
        slug = user["slug"]
        old = tunnels.get(slug)
        if old is not None:
            old.fail_all("Superseded by a newer tunnel connection")
            try:
                await old.ws.close(code=4409, reason="Replaced by new connection")
            except Exception:
                pass
        session = TunnelSession(slug=slug, ws=ws)
        tunnels[slug] = session
        origin = _public_origin(slug)
        await session.send_json(
            {
                "type": "ready",
                "slug": slug,
                "origin": origin,
                "mcpUrl": f"{origin}/mcp",
                "dailyLimitBytes": cfg.daily_bytes_limit,
            }
        )
        try:
            while True:
                raw = await ws.receive_text()
                msg = json.loads(raw)
                mtype = msg.get("type")
                if mtype == "ping":
                    await session.send_json({"type": "pong"})
                    continue
                req_id = msg.get("id")
                pending = session.pending.get(req_id) if isinstance(req_id, str) else None
                if pending is None:
                    continue
                if mtype == "res_start":
                    pending.resolve_head(
                        (int(msg.get("status", 200)), list(msg.get("headers") or []))
                    )
                elif mtype == "res_chunk":
                    chunk = base64.b64decode(msg.get("data") or "")
                    pending.bytes_out += len(chunk)
                    if pending.bytes_out > cfg.max_resp_bytes:
                        pending.done = True
                        pending.push_chunk(None)
                        session.pending.pop(req_id, None)
                    elif chunk:
                        pending.push_chunk(chunk)
                elif mtype == "res_end":
                    pending.resolve_head((int(msg.get("status", 200)), list(msg.get("headers") or [])))
                    if not pending.done:
                        pending.done = True
                        pending.push_chunk(None)
                    session.pending.pop(req_id, None)
                elif mtype == "res_error":
                    err = str(msg.get("error") or "Upstream error")
                    pending.fail_head(RuntimeError(err))
                    if not pending.done:
                        pending.done = True
                        pending.push_chunk(None)
                    session.pending.pop(req_id, None)
        except WebSocketDisconnect:
            pass
        except Exception:
            log.debug("Tunnel %s closed with error", slug, exc_info=True)
        finally:
            if tunnels.get(slug) is session:
                tunnels.pop(slug, None)
            session.fail_all("Tunnel disconnected")

    async def handle_proxy(request: Request, slug: str):
        path = request.url.path or "/"
        if not ALLOWED_PATH_RE.match(path):
            return PlainTextResponse("Not Found", status_code=404)

        session = tunnels.get(slug)
        if session is None:
            return PlainTextResponse("Gemini Bridge desktop client is offline.", status_code=503)

        if not limiter.allow(slug):
            return PlainTextResponse("Rate limit exceeded.", status_code=429)

        if db.get_daily_bytes(slug) >= cfg.daily_bytes_limit:
            return PlainTextResponse("Daily relay traffic quota exceeded.", status_code=429)

        body = await request.body()
        if len(body) > cfg.max_req_bytes:
            return PlainTextResponse("Request body too large.", status_code=413)

        req_id = secrets.token_hex(12)
        loop = asyncio.get_running_loop()
        pending = PendingRequest(head_future=loop.create_future())
        session.pending[req_id] = pending

        fwd_headers = [
            [k, v]
            for k, v in request.headers.items()
            if k.lower() not in HOP_BY_HOP_HEADERS and not k.lower().startswith("x-relay-")
        ]
        try:
            await session.send_json(
                {
                    "type": "req",
                    "id": req_id,
                    "method": request.method,
                    "path": path,
                    "query": request.url.query,
                    "headers": fwd_headers,
                    "body": base64.b64encode(body).decode("ascii") if body else "",
                }
            )
            status_code, resp_headers = await asyncio.wait_for(pending.head_future, timeout=cfg.req_timeout_s)
        except asyncio.TimeoutError:
            session.pending.pop(req_id, None)
            return PlainTextResponse("Gateway timeout waiting for local Gemini Bridge.", status_code=504)
        except Exception:
            session.pending.pop(req_id, None)
            return PlainTextResponse("Local Gemini Bridge unavailable.", status_code=502)

        filtered_headers = {
            k: v for k, v in resp_headers if k.lower() not in HOP_BY_HOP_HEADERS
        }

        async def stream_body() -> AsyncIterator[bytes]:
            total_out = 0
            try:
                while True:
                    chunk = await asyncio.wait_for(pending.chunks.get(), timeout=cfg.req_timeout_s)
                    if chunk is None:
                        break
                    total_out += len(chunk)
                    yield chunk
            except asyncio.TimeoutError:
                pass
            finally:
                session.pending.pop(req_id, None)
                db.record_usage(slug, bytes_in=len(body), bytes_out=total_out, requests=1)

        return StreamingResponse(stream_body(), status_code=status_code, headers=filtered_headers)

    def _require_admin(request: Request) -> bool:
        if not cfg.admin_secret:
            return False
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return bool(token) and hmac.compare_digest(token, cfg.admin_secret)

    async def handle_admin_usage(request: Request):
        if not _require_admin(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse({"activeTunnels": len(tunnels), "users": db.top_usage()})

    async def handle_admin_ban(request: Request):
        if not _require_admin(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        payload = await request.json()
        slug = str(payload.get("slug") or "")
        banned = bool(payload.get("banned", True))
        ok = db.set_banned(slug, banned)
        if banned and slug in tunnels:
            sess = tunnels.pop(slug)
            sess.fail_all("Account banned")
            try:
                await sess.ws.close(code=4403, reason="Banned")
            except Exception:
                pass
        return JSONResponse({"ok": ok, "slug": slug, "banned": banned})

    async def handle_catchall(request: Request):
        slug = _extract_subdomain(request)
        if slug is not None:
            return await handle_proxy(request, slug)
        if request.url.path == "/healthz":
            return PlainTextResponse("ok\n")
        return PlainTextResponse("Not Found", status_code=404)

    routes = [
        Route("/", handle_home, methods=["GET"]),
        Route("/auth/google", handle_google_start, methods=["GET", "POST"]),
        Route("/auth/google/callback", handle_google_callback, methods=["GET"]),
        Route("/privacy", handle_privacy, methods=["GET"]),
        Route("/terms", handle_terms, methods=["GET"]),
        Route("/admin/usage", handle_admin_usage, methods=["GET"]),
        Route("/admin/ban", handle_admin_ban, methods=["POST"]),
        WebSocketRoute("/ws/tunnel", handle_ws_tunnel),
        Route("/{path:path}", handle_catchall, methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]),
    ]
    return Starlette(routes=routes)


app = create_app()
