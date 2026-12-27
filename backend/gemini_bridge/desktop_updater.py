"""In-place desktop updater bound to the local Gemini Bridge release repository."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import unquote, urlsplit
import zipfile
from typing import Any

from . import __version__

REPO_SLUG = "20181112523/Milet-Gemini-Bridge"
LATEST_RELEASE_API = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
LATEST_RELEASE_WEB = f"https://github.com/{REPO_SLUG}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{REPO_SLUG}/releases"
ALLOWED_DOWNLOAD_PREFIXES = (
    f"https://github.com/{REPO_SLUG}/releases/download/",
    f"https://github.com/{REPO_SLUG}/archive/",
    f"https://api.github.com/repos/{REPO_SLUG}/zipball/",
    f"https://codeload.github.com/{REPO_SLUG}/",
)
ALLOWED_REDIRECT_PREFIXES = (
    "https://objects.githubusercontent.com/",
    "https://release-assets.githubusercontent.com/",
    "https://codeload.github.com/",
)
UI_ASSET_FILES = (
    "desktop_drawer.js", "bridge_overlay.js", "turn_progress.js", "consent_detector.js",
    "island_motion.js", "api.js", "client.js", "i18n.js", "index.html", "panel.js",
    "renderers.js", "style.css", "locales/en.js", "locales/zh-CN.js",
)
CACHE_TTL_SECONDS = 6 * 3600
MAX_UPDATE_ZIP_BYTES = 40 * 1024 * 1024
EXTENSION_ARCHIVE_MARKERS = ("chromium", "firefox", "extension", ".xpi")


def _validate_download_url(url: str) -> None:
    raw = str(url or "").strip()
    path = unquote(urlsplit(raw).path)
    if (
        not raw.startswith(ALLOWED_DOWNLOAD_PREFIXES)
        or "\\" in path
        or "%" in path
        or any(part in {".", ".."} for part in path.split("/"))
    ):
        raise ValueError(f"更新地址不在 {REPO_SLUG} 白名单内。")


class _PinnedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith(ALLOWED_REDIRECT_PREFIXES):
            _validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def parse_version(raw: str | None) -> tuple[int, int, int, int, tuple]:
    cleaned = str(raw or "").strip().lstrip("vV")
    match = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?", cleaned)
    if not match:
        return (0, 0, 0, -9, ())
    major = int(match.group(1) or 0)
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    suffix = (match.group(4) or "").strip()
    if not suffix:
        return (major, minor, patch, 0, ())
    parts = [(0, int(p)) if p.isdigit() else (1, p.lower()) for p in suffix.split(".") if p]
    if parts and parts[0] == (1, "plus"):
        return (major, minor, patch, 1, tuple(parts[1:]))
    return (major, minor, patch, -1, tuple(parts))


def compare_versions(a: str | None, b: str | None) -> int:
    pa, pb = parse_version(a), parse_version(b)
    return 1 if pa > pb else (-1 if pa < pb else 0)


def _detect_proxy_url() -> str | None:
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = (os.environ.get(env_key) or "").strip()
        if value:
            return value
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                if int(enabled) == 1 and isinstance(server, str) and server.strip():
                    raw = server.strip()
                    if "=" in raw:
                        for seg in raw.split(";"):
                            if seg.lower().startswith(("https=", "http=")):
                                raw = seg.split("=", 1)[1].strip()
                                break
                    return raw if "://" in raw else f"http://{raw}"
        except OSError:
            pass
    return None


def _build_opener() -> urllib.request.OpenerDirector:
    proxy = _detect_proxy_url()
    if proxy and not proxy.lower().startswith("socks"):
        return urllib.request.build_opener(
            _PinnedRedirectHandler(),
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
        )
    return urllib.request.build_opener(_PinnedRedirectHandler())


def _fetch_latest_release_via_web(timeout: float = 12.0) -> dict[str, Any]:
    """Fallback when the GitHub API is rate limited: follow the latest-release redirect."""
    req = urllib.request.Request(
        LATEST_RELEASE_WEB,
        headers={"Accept": "text/html,application/xhtml+xml",
                 "User-Agent": f"Gemini-Bridge-Updater/{__version__}"},
    )
    proxy = _detect_proxy_url()
    if proxy and not proxy.lower().startswith("socks"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        opener = urllib.request.build_opener()
    with opener.open(req, timeout=timeout) as resp:
        final_url = str(resp.geturl() or "").strip()
    match = re.search(
        rf"https://github\.com/{re.escape(REPO_SLUG)}/releases/tag/([^/?#]+)", final_url, flags=re.I,
    )
    if not match:
        raise ValueError("未能从 GitHub Releases 页面解析最新版本号。")
    tag = unquote(match.group(1)).strip()
    return {
        "tag_name": tag,
        "name": f"Gemini Bridge {tag}",
        "html_url": f"https://github.com/{REPO_SLUG}/releases/tag/{tag}",
        "body": "",
        "assets": [],
        "zipball_url": f"https://api.github.com/repos/{REPO_SLUG}/zipball/{tag}",
    }


def _fetch_release_api(timeout: float = 12.0) -> dict[str, Any]:
    req = urllib.request.Request(
        LATEST_RELEASE_API,
        headers={"Accept": "application/vnd.github+json",
                 "User-Agent": f"Gemini-Bridge-Updater/{__version__}"},
    )
    try:
        with _build_opener().open(req, timeout=timeout) as resp:
            return json.loads(resp.read(2 * 1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            return _fetch_latest_release_via_web(timeout=timeout)
        raise


def _read_cache(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except (OSError, ValueError):
        pass
    return {}


def _write_cache(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _pick_download_url(release: dict[str, Any]) -> str:
    assets = release.get("assets") or []
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").lower()
            url = str(asset.get("browser_download_url") or "").strip()
            if any(marker in name for marker in EXTENSION_ARCHIVE_MARKERS):
                continue
            if name.endswith(".zip") and url.startswith(ALLOWED_DOWNLOAD_PREFIXES):
                return url
    zipball = str(release.get("zipball_url") or "").strip()
    if zipball.startswith(ALLOWED_DOWNLOAD_PREFIXES):
        return zipball
    return ""


def check_update(
    directory: Path | str,
    *,
    force: bool = False,
    current_version: str = __version__,
    fetcher=None,
) -> dict[str, Any]:
    """Check the bound repository for a newer release, with a 6-hour cache."""
    cache_path = Path(directory) / "update-cache.json"
    now = time.time()
    if not force:
        cached = _read_cache(cache_path)
        checked_at = float(cached.get("checkedAt") or 0.0)
        if checked_at > 0 and (now - checked_at) < CACHE_TTL_SECONDS and cached.get("latestVersion"):
            latest = str(cached.get("latestVersion") or "")
            return {**cached, "currentVersion": current_version,
                    "hasUpdate": compare_versions(latest, current_version) > 0,
                    "cached": True, "error": ""}
    base = {
        "repo": REPO_SLUG, "currentVersion": current_version, "latestVersion": "",
        "tagName": "", "hasUpdate": False, "downloadUrl": "", "releaseUrl": RELEASES_PAGE_URL,
        "releaseName": "", "notes": "", "checkedAt": now, "cached": False, "error": "",
    }
    try:
        release = (fetcher or _fetch_release_api)()
        if not isinstance(release, dict):
            raise ValueError("GitHub 返回了无效的发布信息。")
        tag = str(release.get("tag_name") or "").strip()
        if not tag:
            raise ValueError("发布信息缺少版本号。")
        latest_ver = tag.lstrip("vV") or current_version
        release_url = str(release.get("html_url") or RELEASES_PAGE_URL).strip()
        if not release_url.startswith(f"https://github.com/{REPO_SLUG}/"):
            release_url = RELEASES_PAGE_URL
        body = str(release.get("body") or "").strip()
        result = {
            **base,
            "latestVersion": latest_ver,
            "tagName": tag,
            "hasUpdate": compare_versions(latest_ver, current_version) > 0,
            "downloadUrl": _pick_download_url(release),
            "releaseUrl": release_url,
            "releaseName": str(release.get("name") or f"v{latest_ver}").strip(),
            "notes": body[:400] + ("…" if len(body) > 400 else ""),
        }
        _write_cache(cache_path, result)
        return result
    except urllib.error.HTTPError as exc:
        message = "尚未发布可用版本" if exc.code == 404 else f"GitHub 接口返回 HTTP {exc.code}"
    except urllib.error.URLError as exc:
        message = f"网络连接失败：{exc.reason}"
    except Exception as exc:  # noqa: BLE001
        message = str(exc) or "检查更新失败"
    return {**base, "error": message}


def _download_zip(url: str, dest_file: Path) -> None:
    _validate_download_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": f"Gemini-Bridge-Updater/{__version__}"})
    total = 0
    with _build_opener().open(req, timeout=60) as resp, dest_file.open("wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPDATE_ZIP_BYTES:
                raise ValueError("更新包体积超过 40 MiB 安全上限，已中止下载。")
            out.write(chunk)


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            if "\\" in name or name.startswith("/") or any(part in {".", ".."} for part in name.split("/")):
                raise ValueError(f"检测到不安全的压缩包路径：{name}")
            member_path = (dest_resolved / name).resolve()
            try:
                member_path.relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"检测到不安全的压缩包路径：{name}") from exc
            member_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, member_path.open("wb") as dst:
                shutil.copyfileobj(src, dst)


def _locate_archive(extract_dir: Path) -> tuple[Path, Path]:
    """Return (package_source_dir, archive_repo_root) inside an extracted archive."""
    candidates: list[Path] = []
    if (extract_dir / "backend" / "gemini_bridge" / "__init__.py").is_file():
        candidates.append(extract_dir)
    for child in sorted(extract_dir.iterdir()):
        if child.is_dir() and (child / "backend" / "gemini_bridge" / "__init__.py").is_file():
            candidates.append(child)
    if not candidates:
        raise ValueError("更新包内未找到有效的 gemini_bridge 程序目录。")
    repo_root = candidates[0]
    return repo_root / "backend" / "gemini_bridge", repo_root


def _read_version(init_py: Path) -> str:
    try:
        text = init_py.read_text(encoding="utf-8", errors="ignore")
        match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
        return match.group(1).strip() if match else ""
    except OSError:
        return ""


def package_dir() -> Path:
    return Path(__file__).resolve().parent


def _copy_file(src: Path, dst: Path, created: list[Path]) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        created.append(dst)
    shutil.copy2(src, dst)


def apply_update(
    install_root: Path | str,
    download_url: str,
    *,
    downloader=None,
) -> dict[str, Any]:
    """Overwrite the installed package (code + ui_assets) with a release archive.

    On any copy error the previous files are restored and newly created files are removed.
    User data outside the package directory is never touched.
    """
    root = Path(install_root).resolve()
    if not (root / "__init__.py").is_file():
        raise ValueError(f"目标目录不是有效的 gemini_bridge 安装目录：{root}")
    if downloader is None:
        _validate_download_url(download_url)
    with tempfile.TemporaryDirectory(prefix="gb_upd_") as tmp:
        tmp_dir = Path(tmp)
        zip_file = tmp_dir / "update.zip"
        extract_dir = tmp_dir / "extracted"
        backup_dir = tmp_dir / "backup"
        extract_dir.mkdir()
        backup_dir.mkdir()
        if downloader is not None:
            downloader(download_url, zip_file)
        else:
            _download_zip(download_url, zip_file)
        _safe_extract_zip(zip_file, extract_dir)
        pkg_src, repo_root = _locate_archive(extract_dir)
        new_version = _read_version(pkg_src / "__init__.py") or "unknown"
        shutil.copytree(
            root, backup_dir / "pkg", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "ui_assets"),
        )
        if (root / "ui_assets").is_dir():
            shutil.copytree(
                root / "ui_assets", backup_dir / "ui_assets",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        created: list[Path] = []
        copied = 0
        try:
            for item in pkg_src.rglob("*"):
                if not item.is_file():
                    continue
                if "__pycache__" in item.parts or item.suffix.lower() in {".pyc", ".pyo"}:
                    continue
                rel = item.relative_to(pkg_src)
                if rel.parts and rel.parts[0] == "ui_assets":
                    continue
                _copy_file(item, root / rel, created)
                copied += 1
            src_assets = repo_root / "extension" / "src"
            if src_assets.is_dir():
                for rel in UI_ASSET_FILES:
                    src_file = src_assets / rel
                    if src_file.is_file():
                        _copy_file(src_file, root / "ui_assets" / rel, created)
                        copied += 1
        except Exception as exc:
            _rollback(root, backup_dir, created)
            raise RuntimeError(f"原地更新失败，已自动回滚：{exc}") from exc
    return {"updated": True, "version": new_version, "installRoot": str(root), "files": copied}


def _rollback(root: Path, backup_dir: Path, created: list[Path]) -> None:
    for path in created:
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass
    for backup_name in ("pkg", "ui_assets"):
        source = backup_dir / backup_name
        if not source.is_dir():
            continue
        target = root if backup_name == "pkg" else root / "ui_assets"
        try:
            for item in source.rglob("*"):
                if item.is_file():
                    rel = item.relative_to(source)
                    dst = target / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dst)
        except OSError:
            pass


def relaunch_command(install_root: Path | str) -> list[str]:
    exe = sys.executable
    if os.name == "nt":
        pythonw = Path(exe).with_name("pythonw.exe")
        if pythonw.is_file():
            exe = str(pythonw)
    return [exe, "-m", "gemini_bridge.cli", "app"]


def schedule_relaunch(install_root: Path | str, *, launcher=None) -> bool:
    """Spawn a detached helper that starts the desktop app again after this process exits."""
    exe = sys.executable
    if os.name == "nt":
        pythonw = Path(exe).with_name("pythonw.exe")
        if pythonw.is_file():
            exe = str(pythonw)
    parent_pid = os.getpid()
    target_cmd = relaunch_command(install_root)
    code = (
        "import ctypes, subprocess, sys, time\n"
        f"pid = {parent_pid}\n"
        "if sys.platform == 'win32':\n"
        "    k32 = ctypes.windll.kernel32\n"
        "    handle = k32.OpenProcess(0x00100000, False, pid)\n"
        "    if handle:\n"
        "        k32.WaitForSingleObject(handle, 20000)\n"
        "        k32.CloseHandle(handle)\n"
        "else:\n"
        "    time.sleep(1.5)\n"
        "time.sleep(0.4)\n"
        f"subprocess.Popen({target_cmd!r}, creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0)"
        " | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)"
        " | getattr(subprocess, 'CREATE_NO_WINDOW', 0))\n"
    )
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    try:
        if launcher is not None:
            launcher([exe, "-c", code], flags)
            return True
        subprocess.Popen([exe, "-c", code], creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
        return True
    except Exception:  # noqa: BLE001
        return False
