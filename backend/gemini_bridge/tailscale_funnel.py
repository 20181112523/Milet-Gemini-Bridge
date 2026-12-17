"""Run only a foreground Funnel owned by Bridge. The user owns the Tailscale login."""

import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time

from .cli import _NO_WINDOW, _attach_windows_kill_on_close_job, stop_tunnel_process
from .i18n import t

DOWNLOAD = "https://tailscale.com/download"
AUTH = re.compile(r"https://login\.tailscale\.com/(?:f/(?:funnel|serve|https)|a/[A-Za-z0-9_-]+)(?:\?[A-Za-z0-9_&=%.-]+)?")
PUBLIC = re.compile(r"(https://(?:[a-z0-9-]+\.)+ts\.net)/?", re.I)


def executable():
    if os.name == "nt":
        for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            if folder := os.environ.get(key):
                path = Path(folder) / "Tailscale" / "tailscale.exe"
                if path.is_file():
                    return str(path)
    return shutil.which("tailscale")


def _status(binary, *command):
    result = subprocess.run(
        [binary, *command, "--json"], stdin=subprocess.DEVNULL, capture_output=True,
        timeout=4, creationflags=_NO_WINDOW,
    )
    if result.returncode:
        raise OSError("Tailscale status unavailable")
    data = json.loads(result.stdout)
    if data is None and command[0] == "serve":
        return {}
    if not isinstance(data, dict):
        raise ValueError("Unexpected Tailscale status")
    return data


def _occupied(config):
    # Foreground entries belong to other CLI sessions, including Serve (private).
    if not isinstance(config, dict):
        return True
    if "443" in (config.get("TCP") or {}):
        return True
    for name in ("Web", "AllowFunnel"):
        if any(host.endswith(":443") for host in config.get(name) or {}):
            return True
    return any(_occupied(item) for item in (config.get("Foreground") or {}).values())


def start(port, stop, directory, notify):
    def message(name):
        return t("desktop.tailscale_" + name, directory=directory)

    while not stop.is_set():
        binary = executable()
        if not binary:
            notify(message("install"), DOWNLOAD)
            stop.wait(5)
            continue
        try:
            status = _status(binary, "status", "--peers=false")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            notify(message("offline"), "")
            stop.wait(5)
            continue
        if status.get("BackendState") != "Running":
            link = status.get("AuthURL") or ""
            notify(message("login"), link if AUTH.fullmatch(link) else "")
            stop.wait(4)
            continue
        try:
            config = _status(binary, "serve", "status")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise ValueError(message("check")) from None
        if _occupied(config):
            raise ValueError(message("busy"))
        break
    else:
        raise InterruptedError

    if stop.is_set():
        raise InterruptedError
    notify(message("starting"), "")
    target = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [binary, "funnel", "--https=443", target], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=_NO_WINDOW,
    )
    lines = queue.Queue()
    finished = threading.Event()

    def drain():
        try:
            for raw in proc.stdout:
                if not finished.is_set():
                    lines.put(raw.decode(errors="replace").strip())
        finally:
            lines.put(None)

    try:
        _attach_windows_kill_on_close_job(proc)
        threading.Thread(target=drain, daemon=True).start()
        deadline = time.monotonic() + 60
        public = False
        origin = ""
        approval = ""
        while not stop.is_set():
            if time.monotonic() >= deadline:
                notify("", "")
                raise ValueError(message("failed"))
            try:
                line = lines.get(timeout=.15)
            except queue.Empty:
                continue
            if line is None:
                if approval:
                    # Some tailnets instruct the CLI to exit after printing
                    # the authorization link. Keep it usable for manual retry.
                    raise ValueError(message("retry"))
                raise ValueError(message("failed"))
            if AUTH.fullmatch(line):
                approval = line
                notify(message("authorize"), line)
                deadline = time.monotonic() + 600
            elif line == "Available on the internet:":
                approval = ""
                notify(message("starting"), "")
                public = True
            elif public and (match := PUBLIC.fullmatch(line)):
                origin = match[1]
            elif origin and line.split() in (["|--", "proxy", target], ["|--", "proxy", target + "/"]):
                if proc.poll() is not None:
                    raise ValueError(message("failed"))
                notify("", "")
                return origin, proc
        raise InterruptedError
    except BaseException:
        stop_tunnel_process(proc)
        raise
    finally:
        finished.set()
