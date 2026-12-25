"""Cloudflare Named Tunnel 引导式配置（登录 → 选域名 → 选/建隧道 → 端口 → Token）。

参考 cloudflare-tunnel-kit 的做法：
- 账号登录态与隧道凭证沿用 cloudflared 自己的目录 ``~/.cloudflared``（cert.pem / <uuid>.json）；
- 建隧道、绑 DNS、取 Token 都走 cloudflared CLI，必要时用 cert.pem 里的 apiToken 走 Cloudflare API 兜底；
- 本地 ingress 配置写到 Gemini Bridge 自己的状态目录，避免和用户其它工具共用的 ~/.cloudflared/config.yml 互相覆盖。

所有函数都返回普通 dict，供 pywebview 直接暴露给前端；失败时带 ``code`` 便于前端本地化提示。
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

API_BASE = "https://api.cloudflare.com/client/v4"
USER_AGENT = "gemini-bridge-cloudflare-setup"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_TUNNEL_TOKEN_RE = re.compile(r"\bey[A-Za-z0-9_\-\.=]{20,}")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_TUNNEL_NAME_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9_-]{0,62}[a-zA-Z0-9])?$")
_LOGIN_URL_RE = re.compile(r"https://dash\.cloudflare\.com/[^\s\"'<>]+")

LOGIN_TIMEOUT = 300
DEFAULT_PORT = 47645

_version_cache: tuple[str, str] | None = None
_login_lock = threading.Lock()
_login: dict = {"proc": None, "started": 0.0, "tail": "", "url": "", "code": "", "detail": "", "done": False}


class CloudflareError(Exception):
    """带错误码的引导配置异常。"""

    def __init__(self, code: str, detail: str = "", *, steps: list[str] | None = None, extra: dict | None = None):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail
        self.steps = steps
        self.extra = extra or {}


# ---------------------------------------------------------------------------
# 基础路径 / 可执行文件
# ---------------------------------------------------------------------------
def cloudflared_home() -> Path:
    return Path.home() / ".cloudflared"


def cert_path() -> Path:
    return cloudflared_home() / "cert.pem"


def _find_exe() -> str | None:
    try:
        from .cli import _find_cloudflared

        return _find_cloudflared()
    except Exception:
        return None


def _require_exe() -> str:
    exe = _find_exe()
    if not exe:
        raise CloudflareError("not_installed", "")
    return exe


def _run(args: list[str], *, timeout: float = 25, env: dict | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise CloudflareError("not_installed", str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"") + (exc.stderr or b"")
        raise CloudflareError("timeout", out.decode("utf-8", "replace")[-300:]) from exc
    raw = (proc.stdout or b"") + (proc.stderr or b"")
    return proc.returncode, raw.decode("utf-8", "replace")


def _version(exe: str) -> str:
    global _version_cache
    if _version_cache and _version_cache[0] == exe:
        return _version_cache[1]
    try:
        _, out = _run([exe, "--version"], timeout=8)
    except CloudflareError:
        return ""
    line = out.strip().splitlines()[0].strip() if out.strip() else ""
    version = line.split("version", 1)[1].strip().split()[0] if "version" in line.lower() else line
    _version_cache = (exe, version)
    return version


# ---------------------------------------------------------------------------
# cert.pem / 账号 API
# ---------------------------------------------------------------------------
def parse_cert(text: str) -> dict | None:
    try:
        parts = str(text or "").split("-----")
        if len(parts) < 3:
            return None
        body = "".join(parts[2].split())
        if not body:
            return None
        padding = "=" * (-len(body) % 4)
        data = json.loads(base64.b64decode(body + padding).decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def cert_payload() -> dict | None:
    try:
        path = cert_path()
        if not path.is_file():
            return None
        payload = parse_cert(path.read_text(encoding="utf-8", errors="replace"))
        if payload and payload.get("apiToken"):
            return payload
    except OSError:
        pass
    return None


def _api_get(path: str, token: str, *, timeout: float = 15) -> dict:
    import httpx

    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    last = ""
    # 先按系统代理走（国内常见），失败再直连一次，避免代理配置拖垮请求。
    for trust_env in (True, False):
        try:
            with httpx.Client(timeout=timeout, trust_env=trust_env, follow_redirects=False) as client:
                response = client.get(API_BASE + path, headers=headers)
            try:
                data = response.json()
            except ValueError:
                data = None
            if isinstance(data, dict) and "success" in data:
                return data
            last = f"HTTP {response.status_code}"
        except Exception as exc:  # noqa: BLE001 - 网络错误统一转成错误码
            last = str(exc) or exc.__class__.__name__
    raise CloudflareError("network", last)


def _api_error(data: dict | None) -> str:
    if not isinstance(data, dict):
        return ""
    errors = data.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            return str(first.get("message") or first.get("code") or "")
    return ""


# ---------------------------------------------------------------------------
# 登录流程
# ---------------------------------------------------------------------------
def _reader(proc: subprocess.Popen) -> None:
    try:
        stream = proc.stdout
        if stream is None:
            return
        while True:
            chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
            if not chunk:
                break
            text = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else str(chunk)
            with _login_lock:
                _login["tail"] = (_login["tail"] + text)[-2000:]
                if not _login["url"]:
                    match = _LOGIN_URL_RE.search(_login["tail"])
                    if match:
                        _login["url"] = match.group(0)
    except Exception:  # noqa: BLE001 - 读取结束即退出
        pass


def _login_snapshot() -> dict:
    """在持有 _login_lock 的前提下整理登录进程状态。"""
    proc = _login["proc"]
    if proc is None:
        return {"pending": False, "url": "", "code": "", "detail": ""}
    if _login["done"]:
        return {"pending": False, "url": _login["url"], "code": _login["code"], "detail": _login["detail"]}
    if cert_payload():
        _login["done"] = True
        _login["code"] = ""
        return {"pending": False, "url": _login["url"], "code": "", "detail": ""}
    exit_code = proc.poll()
    if exit_code is not None:
        _login["done"] = True
        _login["code"] = "login_cancelled" if exit_code not in (0, None) else "login_failed"
        _login["detail"] = _login["tail"].strip()[-300:]
        return {"pending": False, "url": _login["url"], "code": _login["code"], "detail": _login["detail"]}
    if _login["started"] and time.time() - _login["started"] > LOGIN_TIMEOUT:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        _login["done"] = True
        _login["code"] = "login_timeout"
        _login["detail"] = ""
        return {"pending": False, "url": _login["url"], "code": "login_timeout", "detail": ""}
    return {"pending": True, "url": _login["url"], "code": "", "detail": ""}


def status() -> dict:
    exe = _find_exe()
    version = _version(exe) if exe else ""
    payload = cert_payload()
    with _login_lock:
        login = _login_snapshot()
    return {
        "ok": True,
        "installed": bool(exe),
        "executable": exe or "",
        "version": version,
        "loggedIn": bool(payload),
        "accountId": str(payload.get("accountID") or "") if payload else "",
        "login": login,
    }


def start_login(relogin: bool = False) -> dict:
    exe = _find_exe()
    if not exe:
        return {"ok": False, "code": "not_installed"}
    with _login_lock:
        snap = _login_snapshot()
        if snap["pending"]:
            return {"ok": True, "pending": True, "url": snap["url"]}
        if cert_payload() and not relogin:
            return {"ok": True, "loggedIn": True, "pending": False}
        if relogin:
            try:
                cert_path().unlink(missing_ok=True)
            except OSError as exc:
                return {"ok": False, "code": "cert_remove_failed", "detail": str(exc)}
        try:
            proc = subprocess.Popen(
                [exe, "tunnel", "login"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=_NO_WINDOW,
            )
        except OSError as exc:
            return {"ok": False, "code": "login_spawn_failed", "detail": str(exc)}
        _login.update({"proc": proc, "started": time.time(), "tail": "", "url": "", "code": "", "detail": "", "done": False})
        threading.Thread(target=_reader, args=(proc,), daemon=True).start()
    return {"ok": True, "pending": True, "url": ""}


# ---------------------------------------------------------------------------
# 域名 / 隧道 / Token
# ---------------------------------------------------------------------------
def list_zones() -> dict:
    payload = cert_payload()
    if not payload:
        return {"ok": False, "code": "not_logged_in"}
    try:
        data = _api_get("/zones?per_page=50", str(payload.get("apiToken") or ""))
    except CloudflareError as exc:
        return {"ok": False, "code": exc.code, "detail": exc.detail}
    if not data.get("success"):
        return {"ok": False, "code": "zones_failed", "detail": _api_error(data)}
    zones = []
    for item in data.get("result") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").lower() != "active":
            continue
        name = str(item.get("name") or "").strip()
        if name:
            zones.append({"name": name, "id": str(item.get("id") or ""), "status": "active"})
    zones.sort(key=lambda zone: zone["name"])
    return {"ok": True, "zones": zones}


def _parse_tunnel_list(output: str) -> list[dict] | None:
    start = output.find("[")
    end = output.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        raw = json.loads(output[start : end + 1])
    except ValueError:
        return None
    tunnels = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            # cloudflared 用 Go 零值时间 "0001-01-01T00:00:00Z" 表示未删除，不能按真值过滤。
            deleted_at = str(item.get("deleted_at") or "").strip()
            if deleted_at and not deleted_at.startswith("0001-01-01"):
                continue
            tid = str(item.get("id") or "")
            name = str(item.get("name") or "")
            if not tid or not name:
                continue
            conns = item.get("connections")
            tunnels.append({"id": tid, "name": name, "connections": len(conns) if isinstance(conns, list) else 0})
    tunnels.sort(key=lambda t: t["name"].lower())
    return tunnels


def list_tunnels() -> dict:
    exe = _find_exe()
    if not exe:
        return {"ok": False, "code": "not_installed"}
    try:
        code, out = _run([exe, "tunnel", "list", "--output", "json"], timeout=30)
    except CloudflareError as exc:
        return {"ok": False, "code": exc.code, "detail": exc.detail}
    tunnels = _parse_tunnel_list(out)
    if tunnels is None:
        return {"ok": False, "code": "tunnels_failed", "detail": out.strip()[-300:]}
    return {"ok": True, "tunnels": tunnels}


def create_tunnel(name: str) -> dict:
    exe = _require_exe()
    code, out = _run([exe, "tunnel", "create", name], timeout=40)
    low = out.lower()
    if code == 0 and "created tunnel" in low:
        match = _UUID_RE.search(out)
        if match:
            return {"id": match.group(0), "name": name}
        # 输出里没带 ID 时，从列表反查一次
        for tunnel in list_tunnels().get("tunnels", []):
            if tunnel["name"] == name:
                return tunnel
        raise CloudflareError("create_failed", out.strip()[-300:])
    if "already exists" in low or "already have a tunnel" in low or "duplicate" in low:
        raise CloudflareError("tunnel_exists", out.strip()[-300:])
    raise CloudflareError("create_failed", out.strip()[-400:])


def route_dns(tunnel_name: str, hostname: str, *, overwrite: bool = False) -> None:
    exe = _require_exe()
    tmp = Path(tempfile.gettempdir()) / f"gb-cfroute-{os.getpid()}-{int(time.time() * 1000)}.yml"
    tmp.write_text(f"tunnel: {tunnel_name}\n", encoding="utf-8")
    try:
        args = [exe, "tunnel", "--config", str(tmp), "route", "dns"]
        if overwrite:
            args.append("--overwrite-dns")
        args.extend([tunnel_name, hostname])
        code, out = _run(args, timeout=40)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    low = out.lower()
    if "already exists" in low or "record with that host already exists" in low:
        raise CloudflareError("dns_exists", out.strip()[-300:])
    if code != 0 or any(marker in low for marker in ("err ", "failed", "unauthorized", "not found")):
        raise CloudflareError("dns_failed", out.strip()[-400:])


def fetch_token(tunnel_ref: str, tunnel_id: str, account_id: str) -> str:
    """优先用 cloudflared CLI 取 token，失败再用 cert.pem 的账号 apiToken 调 API 兜底。"""
    exe = _find_exe()
    if exe:
        try:
            _, out = _run([exe, "tunnel", "token", tunnel_ref], timeout=25)
            match = _TUNNEL_TOKEN_RE.search(out)
            if match:
                return match.group(0)
        except CloudflareError:
            pass
    payload = cert_payload()
    api_token = str((payload or {}).get("apiToken") or "")
    account = account_id or str((payload or {}).get("accountID") or "")
    if api_token and account and tunnel_id:
        try:
            data = _api_get(f"/accounts/{account}/cfd_tunnel/{tunnel_id}/token", api_token)
            if data.get("success") and data.get("result"):
                return str(data["result"]).strip()
        except CloudflareError:
            pass
    return ""


def _decode_tunnel_token(token: str) -> dict | None:
    try:
        body = token.split(".")[0].strip()
        if not body:
            return None
        padding = "=" * (-len(body) % 4)
        data = json.loads(base64.b64decode(body + padding).decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def ensure_credentials(tunnel_id: str, token: str, account_id: str = "") -> Path:
    """保证 ~/.cloudflared/<uuid>.json 存在；缺失时从 token 里的 tunnelSecret 还原。"""
    home = cloudflared_home()
    cred = home / f"{tunnel_id}.json"
    if cred.is_file():
        return cred
    payload = _decode_tunnel_token(token) if token else None
    secret = ""
    if payload:
        secret = str(payload.get("s") or payload.get("tunnelSecret") or "")
    if not secret:
        raise CloudflareError("creds_failed", "")
    account = account_id or str(payload.get("a") or payload.get("accountTag") or "")
    tid = str(payload.get("t") or payload.get("tunnelID") or tunnel_id)
    try:
        home.mkdir(parents=True, exist_ok=True)
        cred.write_text(
            json.dumps({"AccountTag": account, "TunnelID": tid, "TunnelSecret": secret}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as exc:
        raise CloudflareError("creds_failed", str(exc)) from exc
    return cred


# ---------------------------------------------------------------------------
# 本地 config.yml（ingress 指向本机 Gemini Bridge 端口）
# ---------------------------------------------------------------------------
def normalize_hostname(raw: str) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        text = urlsplit(text).hostname or ""
    text = text.split("/", 1)[0].strip().strip(".")
    return text if _HOSTNAME_RE.match(text) else ""


def clean_tunnel_name(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        raise CloudflareError("invalid_name", "")
    if not _TUNNEL_NAME_RE.match(text):
        raise CloudflareError("invalid_name", text)
    return text


def parse_port(raw) -> int:
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        raise CloudflareError("invalid_port", str(raw or "")) from None
    if not 1024 <= port <= 65535:
        raise CloudflareError("invalid_port", str(port))
    return port


def local_config_path(state_dir, tunnel_id: str) -> Path:
    return Path(state_dir) / "cloudflare" / tunnel_id / "config.yml"


def build_local_config(tunnel_id: str, cred_path, hostname: str, port: int) -> str:
    cred = str(cred_path).replace("\\", "/")
    return (
        "# 由 Gemini Bridge 引导配置生成；修改端口会在这里自动同步\n"
        f"tunnel: {tunnel_id}\n"
        f'credentials-file: "{cred}"\n'
        "ingress:\n"
        f"  - hostname: {hostname}\n"
        f"    service: http://127.0.0.1:{port}\n"
        "  - service: http_status:404\n"
    )


def write_local_config(state_dir, tunnel_id: str, cred_path, hostname: str, port: int) -> Path:
    path = local_config_path(state_dir, tunnel_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".yml.tmp")
        tmp.write_text(build_local_config(tunnel_id, cred_path, hostname, port), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise CloudflareError("config_failed", str(exc)) from exc
    return path


def ensure_config_port(config_path, port: int) -> bool:
    """把已生成的 config.yml 里的本机端口同步成最新偏好，避免改端口后 502。"""
    try:
        path = Path(str(config_path or ""))
        if not path.is_file():
            return False
        text = path.read_text(encoding="utf-8")
        updated = re.sub(r"(service:\s*http://(?:127\.0\.0\.1|localhost):)\d+", rf"\g<1>{int(port)}", text)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            return True
    except (OSError, ValueError, TypeError):
        return False
    return False


# ---------------------------------------------------------------------------
# 一键执行：建隧道 → 绑 DNS → 取 token → 写配置
# ---------------------------------------------------------------------------
def apply(state_dir, request: dict) -> dict:
    payload = request if isinstance(request, dict) else {}
    steps: list[str] = []
    warnings: list[str] = []

    def done(message: str) -> None:
        steps.append(message)

    try:
        hostname = normalize_hostname(payload.get("hostname"))
        if not hostname:
            raise CloudflareError("invalid_hostname", str(payload.get("hostname") or ""))
        port = parse_port(payload.get("port") or DEFAULT_PORT)
        cert = cert_payload()
        if not cert:
            raise CloudflareError("not_logged_in", "")
        _require_exe()
        account_id = str(cert.get("accountID") or "")
        mode = "existing" if str(payload.get("mode") or "").lower() == "existing" else "new"

        if mode == "existing":
            tunnel_id = str(payload.get("tunnelId") or "").strip()
            if not _UUID_RE.fullmatch(tunnel_id):
                raise CloudflareError("invalid_tunnel", tunnel_id)
            listed = list_tunnels()
            found = next((t for t in listed.get("tunnels", []) if t["id"] == tunnel_id), None)
            if not found:
                raise CloudflareError("tunnel_not_found", tunnel_id)
            tunnel_name = found["name"]
            done(f"选用已有隧道 {tunnel_name}")
        else:
            tunnel_name = clean_tunnel_name(str(payload.get("tunnelName") or ""))
            try:
                created = create_tunnel(tunnel_name)
                tunnel_id = created["id"]
                done(f"已创建隧道 {tunnel_name}")
            except CloudflareError as exc:
                if exc.code != "tunnel_exists":
                    raise
                listed = list_tunnels()
                existing = next((t for t in listed.get("tunnels", []) if t["name"] == tunnel_name), None)
                if not existing:
                    raise CloudflareError("create_failed", exc.detail or tunnel_name) from exc
                tunnel_id = existing["id"]
                warnings.append(f"账号里已有同名隧道 {tunnel_name}，已直接复用")
                done(f"复用已有隧道 {tunnel_name}")

        overwrite = bool(payload.get("overwriteDns"))
        try:
            route_dns(tunnel_name, hostname, overwrite=overwrite)
            done(f"已绑定 DNS {hostname}")
        except CloudflareError as exc:
            if exc.code == "dns_exists" and not overwrite:
                exc.steps = steps
                exc.extra = {
                    "tunnelId": tunnel_id,
                    "tunnelName": tunnel_name,
                    "existingTunnelId": tunnel_id,
                    "origin": f"https://{hostname}",
                    "hostname": hostname,
                    "port": port,
                }
            raise

        token = fetch_token(tunnel_name, tunnel_id, account_id)
        if token:
            done("已获取隧道 Token")
        else:
            warnings.append("未能读取隧道 Token，本地凭证模式仍可使用")
        cred = ensure_credentials(tunnel_id, token, account_id)
        config_path = write_local_config(state_dir, tunnel_id, cred, hostname, port)
        done("已写入本地隧道配置")

        return {
            "ok": True,
            "origin": f"https://{hostname}",
            "hostname": hostname,
            "port": port,
            "tunnelName": tunnel_name,
            "tunnelId": tunnel_id,
            "token": token,
            "configPath": str(config_path),
            "credentialsPath": str(cred),
            "steps": steps,
            "warnings": warnings,
        }
    except CloudflareError as exc:
        return {
            "ok": False,
            "code": exc.code,
            "detail": exc.detail,
            "steps": exc.steps if exc.steps is not None else steps,
            "warnings": warnings,
            **(exc.extra or {}),
        }
    except Exception as exc:  # noqa: BLE001 - 兜底，前端显示错误而不是崩掉
        return {"ok": False, "code": "failed", "detail": str(exc)[-400:], "steps": steps, "warnings": warnings}
