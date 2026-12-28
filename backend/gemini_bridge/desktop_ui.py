"""Windows 任务栏状态控件、桌面灵动岛及按需打开的管理界面。

安全模型：
- 仅使用 127.0.0.1 随机端口提供只读前端静态资源（HTML/JS/CSS/SVG/PNG）；
- 所有权限变更、审批决议、目录添加与配对确认均通过同进程 pywebview js_api
  直接调用本地 native_host.dispatch / SQLite，绝不暴露任何 HTTP 控制接口。
"""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from . import (
    desktop_auto,
    desktop_context,
    desktop_sound,
    memory_store,
)
from .i18n import load_ui_lang_pref, resolve_lang, t, ui_language_payload
from .settings import read_json, state_dir, state_lock, write_json

logger = logging.getLogger(__name__)

TICKET = re.compile(r"(?:[A-Za-z0-9_-]{32}|[0-9a-f]{48})")
ALLOWED_STATIC_EXTS = {".html", ".js", ".css", ".svg", ".png", ".ico"}
OWNER_URL_TICKET_RE = re.compile(r"/owner/([A-Za-z0-9_-]{32}|[0-9a-f]{48})(?:[/?#]|$)")
APPROVE_CMD_TICKET_RE = re.compile(r"\bapprove\s+(?:--\s+)?([A-Za-z0-9_-]{32}|[0-9a-f]{48})\b")


def __getattr__(name):
    """按需转出历史模块级属性，避免模块导入时提前加载重型依赖。"""
    if name in {"native_host", "desktop_updater"}:
        from importlib import import_module

        module = import_module(f".{name}", __package__)
        globals()[name] = module
        return module
    if name in {"OwnerAuth", "ensure_secret_url_token"}:
        from importlib import import_module

        module = import_module(".owner_auth", __package__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def extract_approval_code(raw: str) -> str | None:
    """从纯配对码、approve 命令或浏览器 /owner/<ticket> 链接中提取合法配对码。"""
    text = (raw or "").strip()
    if not text:
        return None
    if TICKET.fullmatch(text):
        return text
    match = OWNER_URL_TICKET_RE.search(text)
    if match and TICKET.fullmatch(match.group(1)):
        return match.group(1)
    match = APPROVE_CMD_TICKET_RE.search(text)
    if match and TICKET.fullmatch(match.group(1)):
        return match.group(1)
    for token in re.split(r"[\s\"']+", text):
        if TICKET.fullmatch(token):
            return token
    return None


def resolve_ui_dir(*, directory: Path | None = None) -> Path:
    """定位前端控制台静态资源目录（支持源码目录与打包目录）。"""
    env_dir = os.environ.get("GEMINI_BRIDGE_UI_DIR")
    candidates: list[Path] = []
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    pkg_dir = Path(__file__).resolve().parent
    # 仓库结构：<repo>/backend/gemini_bridge/desktop_ui.py -> <repo>/extension/src
    if len(pkg_dir.parents) >= 2:
        candidates.append(pkg_dir.parents[1] / "extension" / "src")
    candidates.append(pkg_dir / "ui_assets")
    for candidate in candidates:
        if (candidate / "index.html").is_file() and (candidate / "panel.js").is_file():
            return candidate.resolve()
    raise FileNotFoundError(t("desktop.missing_ui_assets", directory=directory))


def resolve_skill_dir() -> Path | None:
    """定位仓库内置的 gemini-bridge-local-code Skill 目录。"""
    pkg_dir = Path(__file__).resolve().parent
    candidates: list[Path] = [pkg_dir / "skills" / "gemini-bridge-local-code"]
    if len(pkg_dir.parents) >= 2:
        candidates.append(pkg_dir.parents[1] / "skills" / "gemini-bridge-local-code")
    for candidate in candidates:
        if (candidate / "SKILL.md").is_file():
            return candidate.resolve()
    return None


def pending_links(directory: Path, origin=None) -> set[str]:
    """Read only unconfirmed ticket hashes for this server. No raw pairing codes."""
    db_path = directory / "owner.sqlite3"
    if not db_path.is_file():
        return set()
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.08)
        try:
            rows = conn.execute(
                "SELECT k,data FROM records WHERE kind='pending' AND expiry>?",
                (int(time.time()),),
            ).fetchall()
        finally:
            conn.close()
        pending = set()
        for key, raw in rows:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and len(parsed) >= 3 and parsed[2] is False and isinstance(parsed[1], dict):
                    if not origin or parsed[1].get("resource") in (None, origin + "/mcp"):
                        pending.add(key)
            except (ValueError, TypeError):
                continue
        return pending
    except sqlite3.OperationalError:
        raise
    except sqlite3.Error:
        return set()


def count_pending_links(directory: Path) -> int:
    try:
        return len(pending_links(directory))
    except sqlite3.Error:
        return 0


def copy_to_clipboard(text: str) -> bool:
    """将文本写入本机剪贴板（Windows 优先使用 win32clipboard / clip.exe）。"""
    if not text:
        return False
    if sys.platform == "win32":
        try:
            import win32clipboard  # type: ignore
            import win32con  # type: ignore

            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
            finally:
                win32clipboard.CloseClipboard()
            return True
        except Exception:
            try:
                subprocess.run(
                    ["clip.exe"],
                    input=text.encode("utf-16-le"),
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                return True
            except Exception:
                return False
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["pbcopy"]):
        try:
            subprocess.run(
                cmd,
                input=text.encode("utf-8"),
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            continue
    return False


class _ReadOnlyStaticHandler(http.server.SimpleHTTPRequestHandler):
    """仅提供 UI 目录白名单静态文件的最小回环 HTTP 处理器，校验 Host、禁用缓存与目录浏览。"""

    def log_message(self, format, *args):  # noqa: A002
        return

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def list_directory(self, path):
        self.send_error(403, "Directory listing is disabled")
        return None

    def send_head(self):
        expected_host = f"127.0.0.1:{self.server.server_address[1]}"
        if (self.headers.get("Host") or "").strip() != expected_host:
            self.send_error(403, "Invalid Host header")
            return None
        parsed = urlsplit(self.path)
        rel = parsed.path.lstrip("/") or "index.html"
        target = Path(self.translate_path(rel)).resolve()
        root = Path(self.directory).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            self.send_error(404, "Not found")
            return None
        if target.suffix.lower() not in ALLOWED_STATIC_EXTS:
            self.send_error(403, "Forbidden file type")
            return None
        return super().send_head()


class LocalStaticAssetServer:
    """仅绑定 127.0.0.1 随机空闲端口的只读静态资源服务（用于 WebView2 加载 ES Module）。"""

    def __init__(self, ui_dir: Path):
        self.ui_dir = ui_dir.resolve()
        handler = functools.partial(_ReadOnlyStaticHandler, directory=str(self.ui_dir))
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def index_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/index.html?desktop=1"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


DEFAULT_DESKTOP_PREFS = {
    "mode": "tunnel",
    "authMode": "oauth",
    "origin": "",
    "tunnelToken": "",
    "tunnelConfig": "",
    "tunnelName": "",
    "tunnelProvider": "cloudflare",
    "relayUrl": "https://relay.gemini-bridge.bar",
    "relayToken": "",
    "port": None,
}


def sanitize_desktop_prefs(raw: dict | None) -> dict:
    """校验并规范化桌面伴侣服务启动配置。"""
    src = raw if isinstance(raw, dict) else {}
    mode = src.get("mode") if src.get("mode") in ("tunnel", "serve") else "tunnel"
    auth_mode = src.get("authMode") if src.get("authMode") in ("oauth", "secret-url") else "oauth"
    origin = str(src.get("origin") or "").strip()
    tunnel_token = str(src.get("tunnelToken") or "").strip()
    tunnel_config = str(src.get("tunnelConfig") or "").strip()
    tunnel_name = str(src.get("tunnelName") or "").strip()
    relay_url = str(src.get("relayUrl") or "").strip() or "https://relay.gemini-bridge.bar"
    relay_token = str(src.get("relayToken") or "").strip()
    provider_raw = src.get("tunnelProvider")
    provider = provider_raw if provider_raw in ("cloudflare", "tailscale", "relay") else "cloudflare"
    port_raw = src.get("port")
    port = None
    if port_raw not in (None, ""):
        try:
            val = int(port_raw)
            if 1024 <= val <= 65535:
                port = val
        except (TypeError, ValueError):
            port = None
    return {
        "mode": mode,
        "authMode": auth_mode,
        "origin": origin,
        "tunnelToken": tunnel_token,
        "tunnelConfig": tunnel_config,
        "tunnelName": tunnel_name,
        "tunnelProvider": provider,
        "relayUrl": relay_url,
        "relayToken": relay_token,
        "port": port,
    }


def load_desktop_prefs(directory: Path) -> dict:
    raw = read_json(directory / "desktop_prefs.json", {})
    return sanitize_desktop_prefs(raw)


def save_desktop_prefs(directory: Path, prefs: dict) -> dict:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cleaned = sanitize_desktop_prefs(prefs)
    with state_lock(directory, name="desktop_prefs.lock", blocking=True):
        write_json(directory / "desktop_prefs.json", cleaned)
    return cleaned


LOG_LIMIT = 256 * 1024


def log_startup_failure(directory: Path, exc: BaseException) -> None:
    """Append why a service start failed to desktop.log.

    The companion runs windowless (pythonw) and its worker failures would
    otherwise be invisible: the panel shows a one-line error and nothing at all
    survives for later diagnosis. Keeping the traceback on disk is what makes a
    Quick Tunnel 429, a busy port, or a missing cloudflared explainable after
    the fact.
    """
    try:
        import traceback

        path = directory / "desktop.log"
        if path.is_file() and path.stat().st_size > LOG_LIMIT:
            path.replace(directory / "desktop.log.1")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] service start failed: {exc!r}\n")
            fh.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            fh.write("\n")
    except Exception:
        pass


RETRY_DELAY = 2


def _health_ready(base, *, local=False):
    # Never send the private MCP path, owner nonce or a real tool request.
    import httpx

    def _probe(trust_env):
        try:
            with httpx.stream("GET", base + "/healthz", timeout=5 if local else 12, trust_env=trust_env,
                              follow_redirects=False, headers={"Cache-Control": "no-cache"}) as response:
                if response.status_code != 200:
                    return False
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > 16:
                        return False
                return body.strip() == b"ready"
        except (httpx.HTTPError, OSError, ValueError):
            return False

    if local:
        return _probe(False)
    if _probe(True):
        return True
    # System proxies can stall or drop Cloudflare probes even when the tunnel is healthy;
    # re-verify once via a direct connection before counting a failure.
    return _probe(False)


def _monitor_tunnel(done, origin, port, report, *, initial_delay=5, max_failures=3):
    failures = 0
    delay = initial_delay
    while not done.wait(delay):
        if _health_ready(origin):
            failures = 0
            delay = 30
        else:
            # A busy local server cannot be fixed by rotating its public URL.
            failures = failures + 1 if _health_ready(f"http://127.0.0.1:{port}", local=True) else 0
            delay = 15
            if not failures:
                continue
        if done.is_set():
            return
        report(failures)
        if failures >= max_failures:
            return


class QuickTunnelCooldown:
    delays = (60, 300, 900, 1800, 3600)

    def __init__(self, directory):
        self.path = directory / "quick_tunnel_retry.json"
        self.step = self.until = 0
        try:
            saved = read_json(self.path, {})
            step, until = saved.get("step"), saved.get("until")
            if type(step) is int and 0 < step <= len(self.delays) and type(until) is int and 0 < until < 2**35:
                self.step, self.until = step, until
        except (AttributeError, ValueError, OSError):
            logger.warning("Could not read Quick Tunnel cooldown")

    def limited(self, retry_after):
        import math

        self.step = min(self.step + 1, len(self.delays))
        self.until = math.ceil(time.time() + max(self.delays[self.step - 1], retry_after))
        try:
            write_json(self.path, {"step": self.step, "until": self.until})
        except OSError:
            logger.warning("Could not persist Quick Tunnel cooldown")

    def reset(self):
        self.step = self.until = 0
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not clear Quick Tunnel cooldown")


class ServiceController:
    """托管后台 MCP 服务（serve/tunnel）与授权模式（oauth/secret-url）的启停控制器。"""

    def __init__(self, directory: Path, initial_config: dict | None = None, *, runner=None):
        self.directory = directory
        self._runner = runner
        self._lock = threading.RLock()
        base = load_desktop_prefs(directory)
        if isinstance(initial_config, dict):
            base = sanitize_desktop_prefs({**base, **initial_config})
            self._no_plugins = bool(initial_config.get("noPlugins", False))
            self._plugins = list(initial_config.get("plugins") or [])
            self._enable_power = bool(initial_config.get("enablePower", False))
            self._approval_wait = initial_config.get("approvalWait")
        else:
            self._no_plugins = False
            self._plugins = []
            self._enable_power = False
            self._approval_wait = None
        self._prefs = base
        self._lifecycle = "stopped"
        self._origin = ""
        self._mcp_path = ""
        self._active_mode = base["mode"]
        self._active_auth = base["authMode"]
        self._error = ""
        self._stop_event: threading.Event | None = None
        self._service = None
        self._worker: threading.Thread | None = None
        self._run_seq = 0
        self._url_change = None
        self._health_warning = ""
        self._recovered = None
        self._tailscale_link = ""
        self._suggest_tailscale = False
        self._retry_until = 0
        self._last_endpoint = None
        self._endpoint_file = directory / "last_endpoint.json"
        try:
            self._last_endpoint = read_json(self._endpoint_file, {}).get("digest")
        except (AttributeError, OSError, ValueError):
            pass
        self._tunnel_proc = None
        self._tunnel_origin = ""
        self._tunnel_key = None

    def _record_endpoint(self, digest, first_endpoint):
        # Only a fingerprint survives restarts. A failed first URL can still
        # have been copied by the user before the first successful probe.
        if digest == self._last_endpoint:
            return
        if self._last_endpoint or first_endpoint != digest:
            self._url_change = digest
        self._last_endpoint = digest
        try:
            write_json(self._endpoint_file, {"digest": digest})
        except OSError:
            logger.warning("Could not save tunnel address fingerprint")

    def status(self) -> dict:
        with self._lock:
            origin = self._origin
            mcp_path = self._mcp_path
            lifecycle = self._lifecycle
            if not origin and lifecycle == "running" and self._active_mode != "tunnel":
                rt = read_json(self.directory / "runtime.json", {})
                origin = rt.get("origin") or ""
                mcp_path = rt.get("mcpPath") or "/mcp"
            tunnel_warning = ""
            if self._tunnel_proc is not None and self._tunnel_proc.poll() is None:
                raw_warning = getattr(self._tunnel_proc, "_gb_tunnel_warning", None)
                if isinstance(raw_warning, str):
                    tunnel_warning = raw_warning
            app = getattr(getattr(self._service, "config", None), "app", None)
            trace = getattr(getattr(app, "state", None), "connection_trace", None)
            return {
                "diagnostics": trace.snapshot() if trace else [],
                "lifecycle": lifecycle,
                "mode": self._active_mode,
                "authMode": self._active_auth,
                "origin": origin,
                "mcpPath": mcp_path,
                "mcpEndpoint": f"{origin}{mcp_path}" if (origin and mcp_path) else "",
                "error": self._error,
                "tunnelWarning": self._health_warning or tunnel_warning,
                "suggestTailscale": self._suggest_tailscale and lifecycle == "running",
                "retrySeconds": max(0, self._retry_until - int(time.time())),
                "urlChange": self._url_change,
                "tailscaleAction": ("install" if self._tailscale_link == "https://tailscale.com/download"
                                    else "authorize" if self._tailscale_link else ""),
                "recovered": self._recovered,
                "prefs": dict(self._prefs),
            }

    def start(self, config: dict | None = None) -> dict:
        with self._lock:
            if config is not None:
                self._prefs = save_desktop_prefs(self.directory, {**self._prefs, **config})
                if "approvalWait" in config:
                    self._approval_wait = config.get("approvalWait")
            else:
                self._prefs = save_desktop_prefs(self.directory, self._prefs)
            if self._worker is not None and self._worker.is_alive():
                return {
                    **self.status(),
                    "ok": False,
                    "error": t("desktop.service_already_running", directory=self.directory),
                }
            prefs = dict(self._prefs)
            approval_wait = self._approval_wait
            tunnel_provider = prefs["tunnelProvider"]
            self._run_seq += 1
            seq = self._run_seq
            stop_event = threading.Event()
            self._stop_event = stop_event
            self._service = None
            self._lifecycle = "starting"
            self._active_mode = prefs["mode"]
            self._active_auth = prefs["authMode"]
            self._origin = ""
            self._mcp_path = ""
            self._error = ""

            args = SimpleNamespace(
                command=prefs["mode"],
                mode=prefs["mode"],
                auth=prefs["authMode"],
                origin=prefs["origin"] or None,
                tunnel_token=prefs["tunnelToken"] or None,
                tunnel_config=prefs.get("tunnelConfig") or None,
                tunnel_name=prefs.get("tunnelName") or None,
                port=prefs["port"],
                no_plugins=self._no_plugins,
                plugin=list(self._plugins) if self._plugins else None,
                enable_power=self._enable_power,
                approval_wait=approval_wait,
                tunnel_provider=tunnel_provider,
                relay_url=prefs.get("relayUrl") or None,
                relay_token=prefs.get("relayToken") or None,
            )
            if (
                prefs["mode"] == "tunnel"
                and tunnel_provider == "cloudflare"
                and prefs.get("tunnelConfig")
            ):
                # 引导配置生成的本地 config.yml 里写着本机 ingress 端口，改端口后需要跟着同步。
                try:
                    from .cloudflare_setup import ensure_config_port

                    ensure_config_port(prefs["tunnelConfig"], prefs["port"] or 47645)
                except Exception:  # noqa: BLE001 - 同步失败交给隧道启动时的报错兜底
                    logger.warning("Could not sync local tunnel config port")

            def on_ready(origin, service, mcp_path="/mcp", auth_mode="oauth"):
                with self._lock:
                    if self._run_seq != seq or stop_event.is_set():
                        return
                    self._service = service
                    self._origin = origin
                    self._mcp_path = mcp_path
                    self._active_auth = auth_mode
                    self._lifecycle = "running"
                    self._error = ""

            self._health_warning = ""
            self._retry_until = 0
            self._suggest_tailscale = False
            self._recovered = None
            self._url_change = None

            def worker():
                from .cli import run, stop_tunnel_process

                try:
                    if self._runner is None and prefs["mode"] == "tunnel":
                        self.run_managed(args, on_ready, stop_event)
                    else:
                        (self._runner or run)(self.directory, args, mode=prefs["mode"],
                                              on_ready=on_ready, stop_event=stop_event)
                except BaseException as exc:
                    if self._lifecycle != "stopping" and not isinstance(exc, KeyboardInterrupt):
                        # If another healthy instance already holds bridge.lock, attach cleanly instead of failing.
                        from .native_host import health as probe_health

                        live_origin, _ = probe_health(self.directory)
                        if live_origin and "instance lock" in str(exc).lower():
                            rt = read_json(self.directory / "runtime.json", {})
                            with self._lock:
                                self._origin = live_origin
                                self._mcp_path = rt.get("mcpPath") or "/mcp"
                                self._active_auth = rt.get("authMode") or self._active_auth
                                self._lifecycle = "running"
                                self._error = ""
                            return
                        log_startup_failure(self.directory, exc)
                        with self._lock:
                            self._error = str(exc)
                            self._lifecycle = "error"
                finally:
                    if self._lifecycle != "stopping":
                        stop_tunnel_process(self._detach_tunnel())
                    with self._lock:
                        if self._lifecycle not in ("error", "running"):
                            self._lifecycle = "stopped"
                            self._origin = self._mcp_path = self._health_warning = ""
                            self._retry_until = 0
                            self._tailscale_link = ""
                            self._service = None

            self._worker = threading.Thread(target=worker, daemon=True)
            self._worker.start()
            return {"ok": True, **self.status()}

    def _detach_tunnel(self):
        with self._lock:
            proc = self._tunnel_proc
            self._tunnel_proc = self._tunnel_key = None
            self._tunnel_origin = ""
            return proc

    def run_managed(self, args, on_ready, stop, *, console=False):
        from . import cli

        token = args.tunnel_token or os.environ.get("GEMINI_BRIDGE_TUNNEL_TOKEN") or ""
        fixed = args.origin or os.environ.get("GEMINI_BRIDGE_ORIGIN") or ""
        config_path = (
            getattr(args, "tunnel_config", None)
            or os.environ.get("GEMINI_BRIDGE_TUNNEL_CONFIG")
            or ""
        )
        tunnel_name = getattr(args, "tunnel_name", None) or os.environ.get("GEMINI_BRIDGE_TUNNEL_NAME") or ""
        provider = args.tunnel_provider or os.environ.get("GEMINI_BRIDGE_TUNNEL_PROVIDER") or "cloudflare"
        tailscale = provider == "tailscale"
        relay = provider == "relay"
        if provider != "cloudflare" or not Path(str(config_path)).is_file():
            config_path = ""
        named = bool(token or config_path)
        saved_prefs = load_desktop_prefs(self.directory) if relay else None
        relay_url = (
            getattr(args, "relay_url", None)
            or os.environ.get("GEMINI_BRIDGE_RELAY_URL")
            or (saved_prefs.get("relayUrl") if saved_prefs else "")
            or DEFAULT_DESKTOP_PREFS["relayUrl"]
        )
        relay_token = (
            getattr(args, "relay_token", None)
            or os.environ.get("GEMINI_BRIDGE_RELAY_TOKEN")
            or (saved_prefs.get("relayToken") if saved_prefs else "")
        )
        if tailscale or relay:
            token = fixed = config_path = tunnel_name = ""
            named = False
        quick = not tailscale and not relay and not named
        cooldown = QuickTunnelCooldown(self.directory) if quick else None
        delay = RETRY_DELAY
        first_endpoint = None
        retry_at = 0
        thread = None
        key = None
        if self._tunnel_key and args.port is None and not os.environ.get("GEMINI_BRIDGE_PORT"):
            args.port = self._tunnel_key[0]

        def target(port):
            nonlocal key
            key = (
                port,
                token,
                fixed if named else "",
                provider,
                relay_url if relay else "",
                config_path,
                tunnel_name if config_path else "",
            )
            if self._tunnel_proc is not None and self._tunnel_key != key:
                cli.stop_tunnel_process(self._detach_tunnel())
            return self._tunnel_origin or f"http://127.0.0.1:{port}"

        def warn(message):
            if console and message != self._health_warning:
                print(message, flush=True)
            self._health_warning = message

        def tailscale_status(message, link):
            with self._lock:
                if console and link and link != self._tailscale_link:
                    print(link, flush=True)
                self._tailscale_link = link
                warn(message)

        def suggest_alternative():
            if not tailscale and not self._suggest_tailscale:
                self._suggest_tailscale = True
                if console:
                    print("You can also use gemini-bridge tunnel --tunnel-provider tailscale", flush=True)

        def warn_retry(reason, deadline):
            suggest_alternative()
            warn(t("desktop.tunnel_retry", directory=self.directory,
                   warning=t("desktop.tunnel_" + reason, directory=self.directory),
                   retry_at=time.strftime("%H:%M:%S", time.localtime(deadline))))

        def backoff(reason):
            nonlocal retry_at, delay
            retry_at = time.time() + delay
            delay = min(120, delay * 2)
            warn_retry(reason, retry_at)

        def provision(service):
            while not stop.is_set():
                if quick and cooldown.until > time.time():
                    self._retry_until = cooldown.until
                    warn_retry("limited", cooldown.until)
                    if stop.wait(min(30, max(0, cooldown.until - time.time()))):
                        return
                    continue
                if stop.wait(max(0, retry_at - time.time())):
                    return
                self._retry_until = 0
                self._health_warning = t("desktop.tailscale_starting" if tailscale else "desktop.tunnel_reconnecting",
                                         directory=self.directory)
                try:
                    if relay:
                        if not relay_token:
                            raise ValueError("Relay token is required. Run `gemini-bridge relay-login` or pass --relay-token.")
                        from .relay_client import start_relay_tunnel

                        url, proc = start_relay_tunnel(relay_url, relay_token, key[0], stop_event=stop)
                    elif tailscale:
                        from .tailscale_funnel import start as start_funnel

                        url, proc = start_funnel(key[0], stop, self.directory, tailscale_status)
                    elif named:
                        url, proc = cli.start_named_tunnel_process(
                            token,
                            fixed,
                            key[0],
                            directory=self.directory,
                            config=config_path or None,
                            name=tunnel_name or None,
                        )
                    else:
                        url, proc = cli.start_quick_tunnel_process(
                            key[0], stop_event=stop, directory=self.directory, provider=args.tunnel_provider)
                except (cli.QuickTunnelUnavailable, OSError, RuntimeError) as exc:
                    if isinstance(exc, cli.QuickTunnelLimited):
                        cooldown.limited(exc.retry_after)
                    else:
                        backoff("tailscale" if tailscale else "unavailable")
                    continue
                except ValueError as exc:
                    suggest_alternative()
                    warn(str(exc))
                    return
                with self._lock:
                    if not stop.is_set():
                        self._tunnel_origin, self._tunnel_proc, self._tunnel_key = url, proc, key
                        self._health_warning = ""
                        service.config.app.switch(url)
                        return
                cli.stop_tunnel_process(proc)
                return

        def monitor(service, origin, path):
            nonlocal first_endpoint
            digest = hashlib.sha256((origin + path).encode()).hexdigest()
            first_endpoint = first_endpoint or digest
            done, failed = threading.Event(), threading.Event()

            failure_threshold = 5 if named else 3

            def report(failures):
                nonlocal delay
                with self._lock:
                    if done.is_set() or stop.is_set() or (not console and self._service is not service):
                        return
                    if failures:
                        self._health_warning = t("desktop.tunnel_unreachable", directory=self.directory)
                        if failures >= failure_threshold:
                            failed.set()
                        return
                    delay = RETRY_DELAY
                    self._suggest_tailscale = False
                    self._health_warning = ""
                    if quick and cooldown.step:
                        cooldown.reset()
                        if self._last_endpoint in (None, digest) and first_endpoint == digest:
                            self._recovered = str(time.time_ns())
                    if not console:
                        self._record_endpoint(digest, first_endpoint)

            monitor_kwargs = {"initial_delay": 12, "max_failures": failure_threshold} if named else {}
            threading.Thread(
                target=_monitor_tunnel,
                daemon=True,
                args=(done, origin, key[0], report),
                kwargs=monitor_kwargs,
            ).start()
            try:
                while not stop.is_set() and self._tunnel_proc.poll() is None and not failed.wait(.2):
                    pass
            finally:
                done.set()
            if not stop.is_set():
                cli.stop_tunnel_process(self._detach_tunnel())
                with self._lock:
                    self._origin = self._mcp_path = ""
                    self._url_change = self._recovered = None
                    backoff("unreachable")
                    service.config.app.switch(f"http://127.0.0.1:{key[0]}")

        def ready(origin, service, path, auth):
            nonlocal thread
            if thread:
                thread.join()
            local = origin.startswith("http://127.0.0.1:")

            def supervise():
                # uvicorn calls on_ready before its ASGI lifespan has started.
                while not service.started:
                    if stop.wait(.02):
                        return
                on_ready("" if local else origin, service, path, auth)
                if local:
                    provision(service)
                else:
                    monitor(service, origin, path)

            thread = threading.Thread(target=supervise, daemon=True)
            thread.start()

        try:
            cli.run(self.directory, args, mode="tunnel", on_ready=ready, stop_event=stop, origin_provider=target)
        finally:
            stop.set()
            if thread:
                thread.join()

    def _stop_worker(self, *, keep_tunnel: bool = False) -> dict:
        with self._lock:
            worker = self._worker
            stop_event = self._stop_event
            svc = self._service
            if worker is not None and worker.is_alive():
                self._lifecycle = "stopping"
                if stop_event is not None:
                    stop_event.set()
                if svc is not None:
                    svc.should_exit = True
        if worker is not None and worker.is_alive():
            worker.join(timeout=8)
        still_alive = worker is not None and worker.is_alive()
        with self._lock:
            if not keep_tunnel and self._tunnel_proc is not None:
                from .cli import stop_tunnel_process

                stop_tunnel_process(self._tunnel_proc)
                self._tunnel_proc = None
                self._tunnel_origin = ""
                self._tunnel_key = None
            if not still_alive:
                self._health_warning = ""
                self._url_change = None
                self._lifecycle = "stopped"
                self._origin = ""
                self._mcp_path = ""
                self._service = None
                if not keep_tunnel:
                    self._error = ""
        if still_alive:
            return {
                **self.status(),
                "ok": False,
                "error": t("desktop.service_still_stopping", directory=self.directory),
            }
        return {"ok": True, **self.status()}

    def stop(self) -> dict:
        return self._stop_worker(keep_tunnel=False)

    def restart(self, config: dict | None = None) -> dict:
        with self._lock:
            next_prefs = sanitize_desktop_prefs({**self._prefs, **(config or {})})
            keep = (
                next_prefs["mode"] == "tunnel"
                and next_prefs["tunnelProvider"] == self._prefs["tunnelProvider"]
                and not self._health_warning
                and self._tunnel_proc is not None and self._tunnel_proc.poll() is None
            )
        stopped = self._stop_worker(keep_tunnel=keep)
        if not stopped.get("ok"):
            return stopped
        return self.start(config)

    @staticmethod
    def _restore_secret_file(secret_path: Path, had_secret: bool, previous_bytes: bytes | None) -> None:
        try:
            if had_secret and previous_bytes is not None:
                try:
                    parsed = json.loads(previous_bytes.decode("utf-8"))
                    write_json(secret_path, parsed)
                except (ValueError, UnicodeDecodeError):
                    tmp = secret_path.with_suffix(".tmp")
                    tmp.write_bytes(previous_bytes)
                    os.replace(tmp, secret_path)
            else:
                secret_path.unlink(missing_ok=True)
        except OSError:
            pass

    def rotate_secret(self) -> dict:
        secret_path = self.directory / "secret_url.json"
        had_secret = secret_path.is_file()
        previous_bytes = secret_path.read_bytes() if had_secret else None
        with self._lock:
            should_restart = (
                self._worker is not None
                and self._worker.is_alive()
                and self._active_auth == "secret-url"
            )
        from .owner_auth import ensure_secret_url_token

        ensure_secret_url_token(self.directory, rotate=True)
        if should_restart:
            try:
                res = self.restart()
            except BaseException:
                self._restore_secret_file(secret_path, had_secret, previous_bytes)
                raise
            if not res.get("ok"):
                self._restore_secret_file(secret_path, had_secret, previous_bytes)
            return res
        return {"ok": True, **self.status()}


class DesktopBridgeApi:
    """暴露给 pywebview 前端的同进程安全桥接对象。"""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        managed_state: dict | None = None,
        controller: ServiceController | None = None,
        skill_dir: Path | None = None,
    ):
        self._directory = directory
        self._managed_state = managed_state if managed_state is not None else {}
        self._controller = controller
        self._skill_dir = skill_dir if skill_dir is not None else resolve_skill_dir()
        self._pending_workspace = {"cid": "", "project": ""}
        self._window = None
        self._drawer = None
        self._island = None
        self._user_pinned = False
        self._request_shutdown = None

    def attach_window(self, window) -> None:
        self._window = window

    def dismiss_drawer(self):
        if self._drawer:
            self._drawer.dismiss()
        elif self._window:
            self._window.destroy()

    def fit_drawer(self, height, tab=None):
        if self._drawer and isinstance(height, (float, int)):
            self._drawer.fit(height, tab if isinstance(tab, str) else None)

    def drawer_ready(self, tab=None):
        if self._drawer:
            self._drawer.notify_ready(tab if isinstance(tab, str) else None)
        return True

    def set_island_enabled(self, enabled):
        if self._island and isinstance(enabled, bool) and self._island.enabled != enabled:
            self._island.toggle()
        return bool(self._island and self._island.enabled)

    def service_card(self):
        from .control_store import client_connected

        info = self.get_desktop_info()
        return {**info, "uiLanguage": ui_language_payload(self.directory),
                "connected": info["lifecycle"] == "running" and client_connected(self.directory, info["origin"])}

    def ui_settings(self) -> dict:
        return desktop_auto.load_ui_settings(self.directory)

    def set_ui_settings(self, config: dict | None = None) -> dict:
        previous = desktop_auto.load_ui_settings(self.directory)
        saved = desktop_auto.save_ui_settings(self.directory, {**previous, **(config or {})})
        result = {**saved, "autoApproved": 0, "policiesUpdated": 0}
        if saved["autoApproveAll"]:
            result["policiesUpdated"] = desktop_auto.apply_auto_allow_all(self.dispatch)["updated"]
            result["autoApproved"] = desktop_auto.auto_approve_pending(self.directory, self.dispatch)
        return result

    def global_policy(self) -> dict:
        return {"policy": desktop_auto.load_ui_settings(self.directory)["defaultPolicy"]}

    def set_global_policy(self, policy: dict | None = None) -> dict:
        previous = desktop_auto.load_ui_settings(self.directory)
        saved = desktop_auto.save_ui_settings(
            self.directory,
            {**previous, "defaultPolicy": policy if isinstance(policy, dict) else {}},
        )
        return {"ok": True, "policy": saved["defaultPolicy"]}

    def pending_workspace(self) -> dict:
        return dict(self._pending_workspace)

    def set_pending_workspace(self, project=None, cid=None) -> dict:
        project_id = project.strip() if isinstance(project, str) else ""
        connection_id = cid.strip() if isinstance(cid, str) else ""
        self._pending_workspace = {"cid": connection_id, "project": project_id}
        return dict(self._pending_workspace)

    def play_ui_chime(self, level: str = "normal") -> bool:
        settings = desktop_auto.load_ui_settings(self.directory)
        if not settings["soundEnabled"]:
            return False
        return desktop_sound.play_chime(level, settings["soundVolume"])

    # ---- 上下文水位 / 检查点 ----
    def context_metrics(self) -> dict:
        return desktop_context.context_metrics(self.directory)

    def set_context_limit(self, limit=256000) -> dict:
        return desktop_context.set_context_limit(self.directory, limit)

    def reset_context_baseline(self) -> dict:
        return desktop_context.reset_context_baseline(self.directory)

    def compact_prompt(self) -> dict:
        return {"prompt": desktop_context.build_compact_prompt("Gemini Bridge")}

    def create_checkpoint(self, title="") -> dict:
        return desktop_context.create_checkpoint(self.directory, title=title if isinstance(title, str) else "")

    # ---- 记忆库 / 检查点管理 ----
    def memory_dirs(self) -> dict:
        mem, ckpt = memory_store.memory_dirs(self.directory)
        return {"memoryDir": str(mem), "checkpointDir": str(ckpt)}

    def memory_projects(self) -> dict:
        mem, ckpt = memory_store.memory_dirs(self.directory)
        return {
            "memoryDir": str(mem),
            "checkpointDir": str(ckpt),
            "projects": [{"name": name, "count": count} for name, count in memory_store.list_memory_projects(mem)],
        }

    def memory_list(self, query="", project="", kind="") -> dict:
        mem, _ = memory_store.memory_dirs(self.directory)
        records = memory_store.list_memories(
            mem,
            query=query if isinstance(query, str) else "",
            project=project if isinstance(project, str) else "",
            kind=kind if isinstance(kind, str) else "",
        )
        return {"items": [r.to_dict() for r in records]}

    def memory_save(self, record: dict | None = None) -> dict:
        data = record if isinstance(record, dict) else {}
        mem, _ = memory_store.memory_dirs(self.directory)
        try:
            saved = memory_store.save_memory_record(
                mem,
                title=str(data.get("title") or ""),
                content=str(data.get("content") or ""),
                kind=str(data.get("kind") or "pin"),
                project_display=str(data.get("projectDisplay") or "global"),
                tags=data.get("tags") if isinstance(data.get("tags"), (str, list)) else "",
                refs=data.get("refs") if isinstance(data.get("refs"), list) else [],
                memory_id=str(data.get("id") or ""),
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "record": saved.to_dict()}

    def memory_delete(self, memory_id="") -> dict:
        mem, _ = memory_store.memory_dirs(self.directory)
        return {"ok": memory_store.delete_memory_record(mem, str(memory_id or ""))}

    def checkpoint_list(self, query="") -> dict:
        _, ckpt = memory_store.memory_dirs(self.directory)
        records = memory_store.list_checkpoints(ckpt, query=query if isinstance(query, str) else "")
        return {"items": [r.to_dict() for r in records]}

    def checkpoint_read(self, checkpoint_id="") -> dict:
        _, ckpt_dir = memory_store.memory_dirs(self.directory)
        target = next(
            (c for c in memory_store.list_checkpoints(ckpt_dir) if c.id == str(checkpoint_id or "").strip()),
            None,
        )
        if target is None:
            return {"ok": False, "error": "未找到该检查点"}
        return {"ok": True, "checkpoint": target.to_dict(),
                "body": memory_store.read_checkpoint_body(target, max_chars=12000)}

    def checkpoint_delete(self, checkpoint_id="") -> dict:
        _, ckpt_dir = memory_store.memory_dirs(self.directory)
        return {"ok": memory_store.delete_checkpoint_record(ckpt_dir, str(checkpoint_id or ""))}

    def memory_inject(self, payload: dict | None = None) -> dict:
        data = payload if isinstance(payload, dict) else {}
        mem, ckpt_dir = memory_store.memory_dirs(self.directory)
        memory_ids = [str(x) for x in (data.get("memoryIds") or []) if str(x).strip()]
        checkpoint_id = str(data.get("checkpointId") or "").strip()
        if checkpoint_id:
            target = next((c for c in memory_store.list_checkpoints(ckpt_dir) if c.id == checkpoint_id), None)
            if target is None:
                return {"ok": False, "error": "未找到该检查点"}
            prompt = memory_store.build_checkpoint_injection_prompt("Gemini Bridge", target)
            label = f"快照·{target.display_title[:14]}"
        else:
            all_records = {r.id: r for r in memory_store.list_memories(mem)}
            chosen = [all_records[mid] for mid in memory_ids if mid in all_records]
            if not chosen:
                return {"ok": False, "error": "请先选择至少一条记忆"}
            prompt = memory_store.build_memories_injection_prompt("Gemini Bridge", chosen)
            label = chosen[0].title[:16] if len(chosen) == 1 else f"{len(chosen)} 条记忆"
        copied = copy_to_clipboard(prompt)
        return {"ok": True, "prompt": prompt, "label": label, "copied": copied}

    def memory_stats(self) -> dict:
        mem, ckpt = memory_store.memory_dirs(self.directory)
        records = memory_store.list_memories(mem)
        checkpoints = memory_store.list_checkpoints(ckpt)
        settings = desktop_auto.load_ui_settings(self.directory)
        tracked: set[str] = set()
        auto_count = 0
        for rec in records:
            tracked.update(rec.refs)
            if memory_store.AUTO_MEMORY_TAG in rec.tags:
                auto_count += 1
        return {
            "memoryCount": len(records),
            "checkpointCount": len(checkpoints),
            "autoCount": auto_count,
            "trackedFiles": len(tracked),
            "autoMemory": bool(settings["autoMemory"]),
        }

    def set_auto_memory(self, enabled=False) -> dict:
        settings = desktop_auto.load_ui_settings(self.directory)
        on = bool(enabled)
        patch: dict = {"autoMemory": on}
        if on:
            metrics = desktop_context.context_metrics(self.directory)
            patch["autoMemorySeq"] = max(int(metrics.get("maxSeq") or 0), 1)
        desktop_auto.save_ui_settings(self.directory, {**settings, **patch})
        stats = self.memory_stats()
        stats["enabled"] = on
        return stats

    # ---- 原地自更新 ----

    def update_badge(self) -> dict:
        from . import desktop_updater

        settings = desktop_auto.load_ui_settings(self.directory)
        if not settings["updateAutoCheck"]:
            return {"enabled": False, "hasUpdate": False}
        try:
            info = desktop_updater.check_update(self.directory)
        except Exception:  # noqa: BLE001
            return {"enabled": True, "hasUpdate": False}
        return {
            "enabled": True,
            "hasUpdate": bool(info.get("hasUpdate")),
            "latestVersion": info.get("latestVersion") or "",
            "latestTag": info.get("tagName") or "",
        }

    def update_check(self, force=False) -> dict:
        from . import desktop_updater

        return desktop_updater.check_update(self.directory, force=bool(force))

    def update_apply(self, download_url="") -> dict:
        from . import desktop_updater

        url = str(download_url or "").strip()
        if not url:
            info = desktop_updater.check_update(self.directory)
            url = str(info.get("downloadUrl") or "")
            if not url:
                return {"ok": False, "error": info.get("error") or "没有可下载的更新包"}
        try:
            result = desktop_updater.apply_update(desktop_updater.package_dir(), url)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        scheduled = desktop_updater.schedule_relaunch(desktop_updater.package_dir())
        if scheduled and self._request_shutdown is not None:
            threading.Thread(target=self._request_shutdown, daemon=True).start()
        return {"ok": True, **result, "relaunchScheduled": scheduled}

    @property
    def directory(self) -> Path:
        return self._directory if self._directory is not None else state_dir()

    @property
    def user_pinned(self) -> bool:
        return self._user_pinned

    def dispatch(self, request: dict) -> dict:
        """与浏览器 Native Messaging 完全一致的控制面分发（显式传递状态目录，无全局 env 竞态）。"""
        if (isinstance(request, dict) and request.get("op") == "dashboard.get"
                and self._drawer and self._island is not None and self._island.toolbar):
            return self._island.toolbar.dashboard(request)
        return self._with_desktop_mcp_endpoint(request, self._dispatch(request))

    def _with_desktop_mcp_endpoint(self, request, reply):
        """桌面端自己的面板可拿到完整 MCP 地址（含 secret-url 路径）；浏览器扩展的
        dashboard.get 仍走 native_host，不会暴露该路径。"""
        if not (isinstance(request, dict) and request.get("op") == "dashboard.get"):
            return reply
        if not (isinstance(reply, dict) and reply.get("ok") is True):
            return reply
        data = reply.get("data")
        service = data.get("service") if isinstance(data, dict) else None
        if not isinstance(service, dict):
            return reply
        origin = str(service.get("origin") or "").rstrip("/")
        if not origin:
            return reply
        mcp_path = ""
        try:
            runtime = read_json(self.directory / "runtime.json", {})
            if isinstance(runtime, dict) and str(runtime.get("origin") or "").rstrip("/") == origin:
                mcp_path = str(runtime.get("mcpPath") or "")
        except OSError:
            mcp_path = ""
        if not mcp_path:
            mcp_path = "/mcp"
        service["mcpPath"] = mcp_path
        service["mcpEndpoint"] = f"{origin}{mcp_path}"
        return reply

    def _dispatch(self, request):
        from . import native_host

        return native_host.dispatch(request, directory=self._directory)

    def get_desktop_info(self) -> dict:
        directory = self.directory
        runtime = read_json(directory / "runtime.json", {})
        if self._controller is not None:
            st = self._controller.status()
            origin = st["origin"] if st["mode"] == "tunnel" else st["origin"] or runtime.get("origin") or ""
            mcp_path = st["mcpPath"] or runtime.get("mcpPath") or ("/mcp" if origin else "")
            auth_mode = runtime.get("authMode") or st["authMode"]
            return {
                "origin": origin,
                "mcpPath": mcp_path,
                "mcpEndpoint": f"{origin}{mcp_path}" if (origin and mcp_path) else "",
                "authMode": auth_mode,
                "mode": st["mode"],
                "lifecycle": st["lifecycle"],
                "diagnostics": st.get("diagnostics", []),
                "prefs": st["prefs"],
                "canControlService": True,
                "islandEnabled": self._island.enabled if self._island else None,
                "pendingLinks": count_pending_links(directory) if auth_mode == "oauth" else 0,
                "alwaysOnTop": self._user_pinned,
                "skillDir": str(self._skill_dir) if self._skill_dir else "",
                "startupError": st["error"],
                "tunnelWarning": st.get("tunnelWarning") or "",
                "suggestTailscale": st.get("suggestTailscale", False),
                "tailscaleAction": st.get("tailscaleAction", ""),
                "managedService": True,
            }
        origin = runtime.get("origin") or self._managed_state.get("origin") or ""
        mcp_path = runtime.get("mcpPath") or ("/mcp" if origin else "")
        auth_mode = runtime.get("authMode") or "oauth"
        prefs = load_desktop_prefs(directory)
        return {
            "origin": origin,
            "mcpPath": mcp_path,
            "mcpEndpoint": f"{origin}{mcp_path}" if (origin and mcp_path) else "",
            "authMode": auth_mode,
            "mode": prefs["mode"],
            "lifecycle": "running" if origin else "stopped",
            "prefs": prefs,
            "canControlService": False,
            "islandEnabled": self._island.enabled if self._island else None,
            "pendingLinks": count_pending_links(directory) if auth_mode == "oauth" else 0,
            "alwaysOnTop": self._user_pinned,
            "skillDir": str(self._skill_dir) if self._skill_dir else "",
            "startupError": self._managed_state.get("error") or "",
            "tunnelWarning": self._managed_state.get("tunnelWarning") or "",
            "managedService": bool(self._managed_state.get("managed", False)),
        }

    def open_tailscale(self) -> bool:
        import webbrowser
        from .tailscale_funnel import AUTH, DOWNLOAD

        link = self._controller._tailscale_link if self._controller else ""
        if link != DOWNLOAD and not AUTH.fullmatch(link):
            return False
        return webbrowser.open(link)

    def start_relay_login(self, relay_url: str) -> dict:
        from .relay_client import start_relay_browser_login

        if self._controller is None:
            return {"ok": False, "error": t("desktop.standalone_mode", directory=self.directory)}
        url = str(relay_url or "").strip()
        if not url:
            return {"ok": False, "error": "Relay URL is required."}

        def _save_and_connect(base, token, _origin, _slug):
            prefs = load_desktop_prefs(self.directory)
            prefs.update(
                {
                    "mode": "tunnel",
                    "tunnelProvider": "relay",
                    "relayUrl": base,
                    "relayToken": token,
                }
            )
            save_desktop_prefs(self.directory, prefs)
            self._controller.restart(prefs)

        return start_relay_browser_login(url, _save_and_connect)

    def start_service(self, config: dict | None = None) -> dict:
        if self._controller is None:
            return {"ok": False, "error": t("desktop.standalone_mode", directory=self.directory)}
        return self._controller.start(config)

    def stop_service(self) -> dict:
        if self._controller is None:
            return {"ok": False, "error": t("desktop.standalone_mode", directory=self.directory)}
        return self._controller.stop()

    def restart_service(self, config: dict | None = None) -> dict:
        if self._controller is None:
            return {"ok": False, "error": t("desktop.standalone_mode", directory=self.directory)}
        return self._controller.restart(config)

    def rotate_secret_url(self) -> dict:
        directory = self.directory
        if self._controller is not None:
            res = self._controller.rotate_secret()
            if res.get("ok"):
                return {"ok": True, "message": t("desktop.secret_rotated", directory=directory), **res}
            return {"ok": False, **res}
        from .owner_auth import ensure_secret_url_token

        ensure_secret_url_token(directory, rotate=True)
        return {"ok": True, "message": t("desktop.secret_rotated_after_restart", directory=directory)}

    # ---- Cloudflare Named Tunnel 引导配置：登录 → 选域名 → 选/建隧道 → 端口 → Token ----
    def cf_status(self) -> dict:
        from . import cloudflare_setup

        return cloudflare_setup.status()

    def cf_login(self, relogin=False) -> dict:
        from . import cloudflare_setup

        return cloudflare_setup.start_login(bool(relogin))

    def cf_zones(self) -> dict:
        from . import cloudflare_setup

        return cloudflare_setup.list_zones()

    def cf_tunnels(self) -> dict:
        from . import cloudflare_setup

        return cloudflare_setup.list_tunnels()

    def cf_apply(self, payload: dict | None = None) -> dict:
        from . import cloudflare_setup

        return cloudflare_setup.apply(self.directory, payload if isinstance(payload, dict) else {})

    def approve_link(self, raw_code: str) -> dict:
        directory = self.directory
        code = extract_approval_code(raw_code)
        if not code:
            return {"ok": False, "error": t("desktop.pairing_code_missing", directory=directory)}
        runtime = read_json(directory / "runtime.json", {})
        if not runtime or not runtime.get("origin"):
            return {"ok": False, "error": t("desktop.pairing_service_unavailable", directory=directory)}
        from .owner_auth import OwnerAuth

        auth = OwnerAuth(directory / "owner.sqlite3", runtime["origin"], "registered project permissions")
        if not auth.approve(code):
            return {"ok": False, "error": t("desktop.pairing_code_invalid", directory=directory)}
        return {"ok": True, "message": t("desktop.pairing_approved", directory=directory)}

    def add_folder_path(self, folder_path: str) -> dict:
        """将指定目录加入工作区白名单（服务在线时热添加，离线时直接写入配置）。"""
        from .workspace_admin import WorkspaceError

        directory = self.directory
        cleaned = (folder_path or "").strip()
        if not cleaned:
            return {"ok": False, "error": t("desktop.no_folder_selected", directory=directory)}
        # 优先尝试通过运行中的控制面热添加（无需重启服务）
        reply = self.dispatch({"v": 1, "op": "projects.add", "path": cleaned})
        if reply.get("ok"):
            data = reply.get("data") or {}
            return {
                "ok": True,
                "projectId": data.get("projectId") or data.get("id") or Path(cleaned).name,
                "path": cleaned,
            }
        # 服务离线时回退到直接修改 projects.json
        error = reply.get("error", {})
        if error.get("code") == "unavailable":
            from .cli import edit_projects

            args = SimpleNamespace(
                command="add",
                path=Path(cleaned),
                name=None,
                default=False,
                replace=False,
                tasks_file=None,
            )
            try:
                with state_lock(directory):
                    project_id = edit_projects(directory, args)
                return {"ok": True, "projectId": project_id, "path": cleaned}
            except WorkspaceError as exc:
                return {"ok": False, "code": exc.code, "path": cleaned, "error": str(exc)}
            except (ValueError, OSError) as exc:
                return {"ok": False, "error": t("desktop.add_folder_error", directory=directory, detail=exc)}
        return {"ok": False, "code": error.get("code"), "path": cleaned,
                "error": error.get("message") or t("desktop.add_folder_failed", directory=directory)}

    def remove_project(self, project_id: str) -> dict:
        """从工作区白名单移除指定项目（不删除磁盘文件；离线时直接更新 projects.json）。"""
        directory = self.directory
        cleaned = (project_id or "").strip()
        if not cleaned:
            return {"ok": False, "error": t("desktop.no_workspace_selected", directory=directory)}
        reply = self.dispatch({"v": 1, "op": "projects.remove", "projectId": cleaned})
        if reply.get("ok"):
            return {"ok": True, **(reply.get("data") or {})}
        error = reply.get("error", {})
        if error.get("code") == "unavailable":
            from .cli import config as read_projects_config, edit_projects

            args = SimpleNamespace(command="remove", name=cleaned)
            try:
                with state_lock(directory):
                    edit_projects(directory, args)
                    latest = read_projects_config(directory)
                return {
                    "ok": True,
                    "removedId": cleaned,
                    "defaultProjectId": latest.get("default"),
                    "projectsCount": len(latest.get("projects") or {}),
                }
            except (ValueError, OSError) as exc:
                return {"ok": False, "error": t("desktop.remove_workspace_error", directory=directory, detail=exc)}
        return {"ok": False, "error": error.get("message") or t("desktop.remove_workspace_failed", directory=directory)}

    def pick_folder_and_add(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": t("desktop.window_not_ready", directory=self.directory)}
        import webview  # type: ignore

        dialog_type = getattr(webview, "FileDialog", None)
        mode = dialog_type.FOLDER if dialog_type is not None else webview.FOLDER_DIALOG
        selected = self._window.create_file_dialog(mode)
        if not selected:
            return {"ok": False, "cancelled": True}
        folder = selected[0] if isinstance(selected, (list, tuple)) else str(selected)
        return self.add_folder_path(folder)

    def copy_text(self, text: str) -> dict:
        ok = copy_to_clipboard(text)
        return {"ok": ok}

    def set_always_on_top(self, enabled: bool) -> dict:
        target = bool(enabled)
        if self._window is not None:
            if not set_window_on_top(self._window, target):
                return {
                    "ok": False,
                    "alwaysOnTop": self._user_pinned,
                    "error": t("desktop.toggle_pin_failed", directory=self.directory),
                }
        self._user_pinned = target
        return {"ok": True, "alwaysOnTop": self._user_pinned}

    def open_skill_folder(self) -> dict:
        if not self._skill_dir or not self._skill_dir.is_dir():
            return {"ok": False, "error": t("desktop.missing_skill_folder", directory=self.directory)}
        try:
            if sys.platform == "win32":
                os.startfile(str(self._skill_dir))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(self._skill_dir)])
            else:
                subprocess.Popen(["xdg-open", str(self._skill_dir)])
            return {"ok": True, "path": str(self._skill_dir)}
        except OSError as exc:
            return {"ok": False, "error": t("desktop.open_skill_folder_error", directory=self.directory, detail=exc)}


@functools.lru_cache(maxsize=1)
def _win32_kernel32():
    import ctypes
    from ctypes import wintypes

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    dll.CreateMutexW.restype = wintypes.HANDLE
    dll.CloseHandle.argtypes = (wintypes.HANDLE,)
    dll.CloseHandle.restype = wintypes.BOOL
    return dll


@functools.lru_cache(maxsize=1)
def _win32_user32():
    import ctypes
    from ctypes import wintypes

    dll = ctypes.WinDLL("user32", use_last_error=True)
    dll.SetWindowPos.argtypes = (
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    )
    dll.SetWindowPos.restype = wintypes.BOOL
    return dll


@functools.lru_cache(maxsize=1)
def _win32_shell32():
    import ctypes
    from ctypes import wintypes

    dll = ctypes.WinDLL("shell32", use_last_error=True)
    dll.SetCurrentProcessExplicitAppUserModelID.argtypes = (wintypes.LPCWSTR,)
    dll.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
    return dll


class SingleInstanceGuard:
    """防止桌面伴侣重复启动多份互相抢锁（Windows 用命名互斥锁，POSIX 用 fcntl.flock），重复启动时自动唤起已有窗口。"""

    def __init__(self, directory: Path):
        self.directory = directory
        self.wakeup_file = directory / "desktop_wakeup"
        self.lock_file = directory / "desktop.lock"
        self._handle = None
        self._lock_fh = None
        self.acquired = False

    def acquire(self) -> bool:
        if sys.platform != "win32":
            import fcntl

            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fh = self.lock_file.open("a", encoding="utf-8")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                self.acquired = False
                return False
            except OSError:
                fh.close()
                raise
            self._lock_fh = fh
            self.acquired = True
            return True
        import ctypes
        import hashlib

        tag = hashlib.sha256(str(self.directory.resolve()).lower().encode("utf-8")).hexdigest()[:16]
        mutex_name = f"Local\\GeminiBridgeDesktopApp_{tag}"
        kernel32 = _win32_kernel32()
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        last_err = ctypes.get_last_error()
        ERROR_ALREADY_EXISTS = 183
        if not handle:
            self.acquired = False
            return False
        if last_err == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            self.acquired = False
            return False
        self._handle = handle
        self.acquired = True
        return True

    @classmethod
    def is_running(cls, directory: Path) -> bool:
        if sys.platform != "win32":
            return False
        import ctypes
        import hashlib

        tag = hashlib.sha256(str(directory.resolve()).lower().encode("utf-8")).hexdigest()[:16]
        mutex_name = f"Local\\GeminiBridgeDesktopApp_{tag}"
        kernel32 = _win32_kernel32()
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenMutexW(SYNCHRONIZE, False, mutex_name)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return False

    def signal_existing(self, tab: str | None = None) -> None:
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            payload = f"tab:{tab}" if tab else str(time.time())
            self.wakeup_file.write_text(payload, encoding="utf-8")
        except OSError:
            pass

    def release(self) -> None:
        if self._lock_fh is not None:
            try:
                import fcntl

                fcntl.flock(self._lock_fh, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._lock_fh.close()
            except Exception:
                pass
            self._lock_fh = None
        if self._handle and sys.platform == "win32":
            try:
                _win32_kernel32().CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        self.acquired = False


class ApprovalWatcher:
    """后台监测本地待审批队列与单实例唤醒信号，有新审批时自动唤起并临时置顶桌面伴侣窗口。"""

    def __init__(self, directory: Path, on_new_pending, on_all_cleared, *,
                 on_wakeup=None, on_tick=None, on_before_poll=None, interval: float = 0.8):
        self.directory = directory
        self.on_new_pending = on_new_pending
        self.on_all_cleared = on_all_cleared
        self.on_wakeup = on_wakeup
        self.on_tick = on_tick
        self.on_before_poll = on_before_poll
        self.interval = interval
        self._stop = threading.Event()
        self._seen_pending: set[str] = set()
        self._had_pending = False
        self._wakeup_warn_until = 0.0
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def poll_once(self) -> set[str]:
        db_path = self.directory / "control.sqlite3"
        if not db_path.is_file():
            current: set[str] = set()
        else:
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
                try:
                    rows = conn.execute(
                        "SELECT id FROM approvals WHERE status='pending' AND expires>?",
                        (time.time(),),
                    ).fetchall()
                finally:
                    conn.close()
                current = {row[0] for row in rows if row and row[0]}
            except (OSError, sqlite3.Error, KeyError, TypeError):
                return set(self._seen_pending)
        new_ids = current - self._seen_pending
        self._seen_pending = current
        if new_ids:
            self._had_pending = True
            self.on_new_pending(sorted(new_ids))
        elif self._had_pending and not current:
            self._had_pending = False
            self._seen_pending.clear()
            self.on_all_cleared()
        return current

    def _check_wakeup(self) -> None:
        if self.on_wakeup is None:
            return
        wake = self.directory / "desktop_wakeup"
        if wake.is_file():
            try:
                raw = wake.read_text(encoding="utf-8", errors="replace").strip()
                wake.unlink(missing_ok=True)
            except FileNotFoundError:
                return
            except OSError as exc:
                now = time.monotonic()
                if now >= self._wakeup_warn_until:
                    self._wakeup_warn_until = now + 60.0
                    logger.warning("Could not consume desktop wakeup signal %s: %s", wake, exc)
                return
            self._wakeup_warn_until = 0.0
            tab = raw[4:] if raw.startswith("tab:") and len(raw) > 4 else None
            try:
                self.on_wakeup(tab)
            except TypeError:
                self.on_wakeup()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self._check_wakeup()
                if self.on_before_poll is not None:
                    self.on_before_poll()
                self.poll_once()
                if self.on_tick is not None:
                    self.on_tick()
            except Exception:
                continue


def set_window_on_top(window, enabled: bool) -> bool:
    """线程安全地切换窗口置顶状态，避免 pywebview WinForms 跨线程写 Form.TopMost 导致界面卡死。"""
    target = bool(enabled)
    if window is None:
        return False
    if sys.platform == "win32":
        uid = getattr(window, "uid", None)
        if uid is not None:
            # Windows 下对真实 pywebview 窗口仅走 WinForms UI 线程派发 + Win32 SetWindowPos；
            # 异常或未找到窗体时记录日志并直接返回 False，绝不回退写 window.on_top 避免跨线程死锁。
            try:
                from webview.platforms import winforms  # type: ignore

                form = winforms.BrowserView.instances.get(uid)
                if form is None or getattr(form, "IsDisposed", False):
                    logger.warning(
                        "Cannot toggle always-on-top: WinForms window instance unavailable (uid=%s)",
                        uid,
                    )
                    return False

                HWND_TOPMOST = -1
                HWND_NOTOPMOST = -2
                SWP_NOSIZE = 0x0001
                SWP_NOMOVE = 0x0002
                SWP_NOACTIVATE = 0x0010
                user32 = _win32_user32()

                def _apply() -> None:
                    if getattr(form, "IsDisposed", False):
                        return
                    hwnd = int(form.Handle.ToInt64())
                    insert_after = HWND_TOPMOST if target else HWND_NOTOPMOST
                    user32.SetWindowPos(
                        hwnd,
                        insert_after,
                        0,
                        0,
                        0,
                        0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                    )

                if form.InvokeRequired:
                    from System import Action  # type: ignore

                    form.BeginInvoke(Action(_apply))
                else:
                    _apply()
                # 仅同步 pywebview 内部标志，避免再次触发非线程安全的 winforms.set_on_top
                try:
                    setattr(window, "_Window__on_top", target)
                except Exception:
                    pass
                return True
            except Exception:
                logger.warning(
                    "Failed to toggle always-on-top on Windows via Win32 SetWindowPos (uid=%s)",
                    uid,
                    exc_info=True,
                )
                return False
    try:
        window.on_top = target
        return True
    except Exception:
        logger.warning("Failed to toggle window.on_top", exc_info=True)
        return False


def _set_windows_app_user_model_id(app_id: str = "GeminiBridge.DesktopCompanion") -> None:
    """为 Windows 进程设置独立 AppUserModelID，确保任务栏显示专属应用图标而非 Python 默认图标。"""
    if sys.platform != "win32":
        return
    try:
        _win32_shell32().SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _resolve_window_icon(ui_dir: Path, directory: Path) -> str | None:
    """定位桌面窗口与任务栏使用的 .ico 应用图标（必要时自动从高清 PNG 生成缓存）。"""
    icons_dir = ui_dir / "icons"
    ico_path = icons_dir / "icon.ico"
    if ico_path.is_file():
        return str(ico_path.resolve())
    for png_name in ("icon-256.png", "icon-128.png", "icon-48.png", "icon-32.png"):
        png_path = icons_dir / png_name
        if png_path.is_file():
            try:
                from PIL import Image  # type: ignore

                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                cached_ico = directory / "app_icon.ico"
                with Image.open(png_path) as img:
                    rgba = img.convert("RGBA")
                    rgba.save(
                        cached_ico,
                        format="ICO",
                        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
                    )
                return str(cached_ico.resolve())
            except Exception:
                return None
    return None


def _load_tray_image(ui_dir: Path):
    from PIL import Image, ImageDraw  # type: ignore

    for name in ("icon-128.png", "icon-48.png", "icon-256.png", "icon-32.png", "icon.ico"):
        icon_path = ui_dir / "icons" / name
        if icon_path.is_file():
            return Image.open(icon_path)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=(51, 103, 232, 255))
    draw.ellipse((20, 20, 44, 44), fill=(255, 255, 255, 255))
    return img


def run_desktop_companion(
    directory: Path,
    *,
    managed_state: dict | None = None,
    controller: ServiceController | None = None,
    use_tray: bool = True,
    start_hidden: bool = False,
    on_shutdown=None,
) -> None:
    """Windows 默认从任务栏操作，需要完整管理界面时再启动 WebView2。"""
    try:
        import webview  # type: ignore
    except ImportError as exc:
        raise ValueError(t("desktop.missing_dependencies", directory=directory)) from exc

    _set_windows_app_user_model_id()

    ui_dir = resolve_ui_dir(directory=directory)
    assets = None
    window = None
    taskbar = None
    open_requested = threading.Event()
    drawer = None
    toolbar = None

    api = DesktopBridgeApi(directory, managed_state=managed_state, controller=controller)
    exiting = threading.Event()
    tray_holder: dict = {"icon": None}
    lang = resolve_lang(load_ui_lang_pref(directory))
    tray_lang = lang

    def show_window(*, focus_approvals: bool = False, force_top: bool = False, tab=None, anchor=None):
        if exiting.is_set():
            return
        if drawer:
            drawer.request(
                tab or "service", anchor, "island" if anchor else "taskbar", bool(anchor),
                origin=(lambda: island.dot_center) if anchor else None,
            )
            return
        try:
            window.show()
            window.restore()
            if force_top or api.user_pinned:
                set_window_on_top(window, True)
            if focus_approvals:
                window.evaluate_js(
                    "window.__geminiBridgeDesktopFocusApprovals && window.__geminiBridgeDesktopFocusApprovals()"
                )
        except Exception:
            pass

    def clear_temp_top():
        if not drawer and window is not None and not api.user_pinned:
            try:
                set_window_on_top(window, False)
            except Exception:
                pass

    def shutdown_all():
        if exiting.is_set():
            return
        exiting.set()
        open_requested.set()
        watcher.stop()
        if tray_holder["icon"] is not None:
            try:
                tray_holder["icon"].stop()
            except Exception:
                pass
        if window is None:
            return
        try:
            if toolbar and toolbar.window:
                toolbar.ready = False
                toolbar.window.destroy()
            window.destroy()
        except Exception:
            pass

    api._request_shutdown = shutdown_all

    def on_closing():
        if not exiting.is_set() and (taskbar or tray_holder["icon"] is not None):
            if drawer:
                threading.Thread(target=drawer.dismiss,daemon=True).start()
                return False
            try:
                window.hide()
            except Exception:
                pass
            return False
        exiting.set()
        return True


    def refresh_language():
        nonlocal lang, tray_lang
        if exiting.is_set():
            return
        # Native Messaging and the companion run in separate processes, so
        # read their shared preference even when the companion is hidden.
        lang = resolve_lang(load_ui_lang_pref(directory))
        icon = tray_holder["icon"]
        if icon is not None and icon.visible and tray_lang != lang:
            icon.update_menu()
            tray_lang = lang
        title = t("desktop.window_title", lang=lang)
        if window is not None and window.events.loaded.is_set() and window.title != title:
            window.title = title

    island = None
    drawer_height = 760
    if sys.platform == "win32" and use_tray:
        from .desktop_drawer import DRAWER_HEIGHT, DrawerHost, bind_document_drop

        drawer_height = DRAWER_HEIGHT
        from .desktop_island import DesktopIsland, load_automation
        from .desktop_toolbar import ToolbarHost
        from .island_activity import IslandActivity
        from .control_store import pending_connection_names, pending_session_names
        from .desktop_notifications import NotificationStack, requests
        drawer = api._drawer = DrawerHost(open_requested)
        activity = IslandActivity(directory)
        island = api._island = DesktopIsland(directory, show_window)
        toolbar = island.toolbar = ToolbarHost(island, api, open_requested)
        island.taskbar_dot = lambda: taskbar.dot_center if taskbar else None
        # Keep the island visible while the closing drawer returns to its dot.
        island.drawer_handle = lambda: drawer.hwnd if drawer.origin is not None else None
        try:
            # 单线程预热 .NET 自动化，避免多线程同时首次导入 clr 触发加载竞态。
            load_automation()
        except Exception:
            logger.exception("Could not preload .NET UI Automation")

    approval_refresh = 0.0
    last_activity_status = None
    last_auto_policy_sync = 0.0
    last_auto_memory_sync = 0.0

    def pending_arrived(_ids):
        settings = desktop_auto.load_ui_settings(directory)
        if settings["autoApproveAll"]:
            return
        if settings["soundEnabled"]:
            level = "normal"
            try:
                items = api.dispatch({"v": 1, "op": "approvals.list"}).get("data", {}).get("items", [])
                for it in items:
                    if it.get("status") == "pending" and (
                        str(it.get("impact") or "").lower() in ("high", "critical")
                        or str(it.get("action") or "").startswith("machine_")
                        or it.get("action") in ("delete", "push", "power")
                    ):
                        level = "high"
                        break
            except Exception:
                pass
            desktop_sound.play_chime(level, settings["soundVolume"])
        if not taskbar:
            show_window(focus_approvals=True, force_top=True)

    def auto_before_poll():
        nonlocal last_auto_policy_sync, last_auto_memory_sync
        settings = desktop_auto.load_ui_settings(directory)
        now = time.monotonic()
        if now - last_auto_memory_sync >= 15.0:
            last_auto_memory_sync = now
            if settings["autoMemory"]:
                try:
                    desktop_context.auto_memory_step(directory)
                except Exception:  # noqa: BLE001
                    pass
        if not settings["autoApproveAll"]:
            return
        if now - last_auto_policy_sync >= 8.0:
            last_auto_policy_sync = now
            desktop_auto.apply_auto_allow_all(api.dispatch, only_if_needed=True)
        desktop_auto.auto_approve_pending(directory, api.dispatch)

    def tick():
        nonlocal approval_refresh, last_activity_status
        refresh_language()
        if not island:
            return
        runtime = read_json(directory / "runtime.json", {})
        service = controller.status() if controller else {}
        online = service["lifecycle"] == "running" if controller else bool(runtime.get("origin"))
        pending = watcher._seen_pending
        if taskbar:
            taskbar.state = online, len(pending)
            taskbar.zh = lang == "zh-CN"
        item = island.state[2]
        if not pending:
            item = None
        elif not item or item["id"] not in pending or time.monotonic() >= approval_refresh:
            # Pick up renames without invoking the health probe on every UI tick.
            approval_refresh = time.monotonic() + 2
            reply = api.dispatch({"v": 1, "op": "approvals.list"})
            items = reply.get("data", {}).get("items", [])
            item = next((i for i in items if i["id"] in pending and i["status"] == "pending"), None)
        taskbar.issue = service_issue(service, lang == "zh-CN")
        taskbar.activity = activity.sample(lang == "zh-CN", item) if online else None
        taskbar.connected = online and activity.connected
        activity_status = (taskbar.activity or {}).get("status")
        if last_activity_status == "running" and activity_status != "running":
            ui_settings = desktop_auto.load_ui_settings(directory)
            if ui_settings["soundEnabled"] and ui_settings["taskDoneSound"]:
                desktop_sound.play_chime("done", ui_settings["soundVolume"])
        last_activity_status = activity_status
        project = read_json(directory / "projects.json", {}).get("default") or ""
        island.chat_info = (project, (taskbar.activity or {}).get("label", ""))
        island.update(online, lang, item, len(pending), connected=taskbar.connected)
        links = set()
        if online and runtime.get("authMode", "oauth") == "oauth":
            try:
                links = pending_links(directory, runtime.get("origin"))
            except sqlite3.OperationalError:
                return  # Keep the current cards during transient database locks.
        if taskbar.notifications:
            taskbar.notifications.snapshot = requests(
                links, pending if online else set(), item, taskbar.activity, lang == "zh-CN",
                pending_connection_names(directory, runtime.get("origin")) if online else {},
                pending_session_names(directory, runtime.get("origin")) if online else {},
                url_change=service.get("urlChange") if online else None,
                recovered=service.get("recovered") if online else None,
                suggest_tailscale=service.get("suggestTailscale", False),
            )

    watcher = ApprovalWatcher(
        directory,
        on_new_pending=pending_arrived,
        on_all_cleared=clear_temp_top,
        on_wakeup=lambda tab=None: show_window(
            focus_approvals=bool(tab and tab.startswith("approval:")),
            force_top=False,
            tab=tab,
        ),
        on_tick=tick,
        on_before_poll=auto_before_poll,
        interval=0.35 if island else 0.8,
    )

    def copy_endpoint_action(_icon, _item):
        info = api.get_desktop_info()
        if info.get("mcpEndpoint"):
            copy_to_clipboard(info["mcpEndpoint"])

    def toggle_pin_action(_icon, _item):
        res = api.set_always_on_top(not api.user_pinned)
        try:
            pinned_js = "true" if res.get("alwaysOnTop") else "false"
            window.evaluate_js(
                f"window.__geminiBridgeDesktopSyncPin && window.__geminiBridgeDesktopSyncPin({pinned_js})"
            )
        except Exception:
            pass

    def toggle_service_action(_icon, _item):
        if controller is None:
            return
        st = controller.status()
        if st["lifecycle"] in ("running", "starting"):
            controller.stop()
        else:
            controller.start()


    def taskbar_menu():
        menu = []
        if controller:
            running = controller.status()["lifecycle"] in ("running", "starting")
            key = "desktop.tray_stop_service" if running else "desktop.tray_start_service"
            menu.append((t(key, lang=lang), lambda: threading.Thread(
                target=toggle_service_action, args=(None, None), daemon=True).start(), False))
        menu.append((t("desktop.tray_quit", lang=lang), shutdown_all, False))
        return menu

    def start_tray():
        if not use_tray or exiting.is_set():
            return
        try:
            import pystray  # type: ignore
        except ImportError:
            return

        def label(key):
            return lambda _item: t(key, lang=lang)

        def service_label(_item):
            running = controller.status()["lifecycle"] in ("running", "starting")
            key = "desktop.tray_stop_service" if running else "desktop.tray_start_service"
            return t(key, lang=lang)

        items = [
            pystray.MenuItem(label("desktop.tray_open_console"), lambda _i, _m: show_window(tab="settings"), default=True),
            pystray.MenuItem(label("desktop.tray_copy_mcp_url"), copy_endpoint_action),
        ]
        if controller is not None:
            items.append(pystray.MenuItem(service_label, toggle_service_action))
        items.extend([
            pystray.MenuItem(
                label("desktop.tray_pin_window"),
                toggle_pin_action,
                checked=lambda _item: api.user_pinned,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(label("desktop.tray_quit"), lambda _i, _m: shutdown_all()),
        ])
        menu = pystray.Menu(*items)
        icon = pystray.Icon("gemini-bridge", _load_tray_image(ui_dir), "Gemini Bridge", menu)
        tray_holder["icon"] = icon
        threading.Thread(target=icon.run, daemon=True).start()

    def on_loaded():
        if taskbar:
            return
        try:
            start_tray()
        except Exception:
            logger.exception("Failed to initialize tray")
            tray_holder["icon"] = None
        if start_hidden and use_tray and not tray_holder["icon"]:
            window.show()
        watcher.start()

    def deliver_dropped_folders(paths):
        drawer._last_drop = time.monotonic()
        folders = [p for p in paths if isinstance(p, str) and os.path.isdir(p)]
        payload = {"paths": folders} if folders else {"error": "not_folder"}
        try:
            window.evaluate_js(
                "window.__bridgeWorkspaceDrop && window.__bridgeWorkspaceDrop("
                + json.dumps(payload, ensure_ascii=False)
                + ")"
            )
        except Exception:
            logger.exception("Could not deliver dropped workspace folders")

    def on_page_ready():
        if drawer:
            window.events.loaded.wait(3)
            drawer.window = window
            bind_document_drop(window, deliver_dropped_folders)
            drawer.present()

    try:
        if island:
            from .taskbar import TaskbarButton, service_issue
            taskbar = drawer.taskbar = TaskbarButton(
                taskbar_menu,
                show_window,
                lambda rect: drawer.request(
                    "settings",
                    rect,
                    "taskbar",
                    True,
                    origin=(lambda pt=taskbar.click_origin: pt or taskbar.dot_center),
                ),
            )
            taskbar.on_outside_press = drawer.outside_press
            taskbar.notifications = NotificationStack(
                lambda tab, source: drawer.request(tab, source.rect, "notification", source=source),
                reviewing=lambda: taskbar.pinned and drawer.tab.startswith("approval:"),
            )
            # Windows 任务栏 Bridge 按钮与系统托盘图标并存，托盘提供常驻的呼出面板与退出入口
            try:
                start_tray()
            except Exception:
                logger.exception("Failed to initialize tray")
                tray_holder["icon"] = None
            watcher.start()
            island.thread.start()
            taskbar.thread.start()
            # Keep WebView2 and its local asset server out of background startup.
            while not open_requested.wait(0.5):
                if exiting.is_set():
                    return
            if exiting.is_set():
                return
        assets = LocalStaticAssetServer(ui_dir)
        assets.start()
        window = webview.create_window(
            title=t("desktop.window_title", lang=lang),
            url=assets.index_url + ("&drawer=1" if sys.platform == "win32" else ""),
            js_api=api,
            width=504 if drawer else 440,
            height=drawer_height,
            min_size=(320, 520) if drawer else (360, 520),
            resizable=not drawer,
            frameless=bool(drawer),
            easy_drag=False,
            hidden=bool(drawer) or (start_hidden and use_tray),
        )
        api.attach_window(window)
        if toolbar:
            from .desktop_toolbar import dwm_transparency_available

            if island and island.enabled and not island.native_island and dwm_transparency_available():
                toolbar.create(webview, assets.index_url)
            else:
                toolbar.failed = True

        window.events.closing += on_closing
        window.events.loaded += on_page_ready
        webview.start(
            on_loaded,
            gui="edgechromium" if sys.platform == "win32" else None,
            icon=_resolve_window_icon(ui_dir, directory),
        )
    finally:
        exiting.set()
        watcher.stop()
        if taskbar:
            taskbar.stop()
        if island:
            island.stop()
        if tray_holder["icon"] is not None:
            try:
                tray_holder["icon"].stop()
            except Exception:
                pass
        if assets:
            assets.stop()
        if on_shutdown is not None:
            try:
                on_shutdown()
            except Exception:
                pass
