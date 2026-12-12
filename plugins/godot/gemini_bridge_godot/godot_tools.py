import asyncio
import atexit
import codecs
import inspect
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.fastmcp import Image
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from gemini_bridge.files import build_path_guard, prepare_write_target, write_bytes_atomic
from gemini_bridge.local_runtime import LocalRun, stop_session
from .game_input import GameStep, play
from .clip_tools import add_clip
from .gopeak_runtime import RuntimeInspector, add_runtime_tool, inspection_args


MAX_LOG_CHARS = 128 * 1024
MAX_RUNNING_SESSIONS = 4
MAX_STORED_SESSIONS = 8
MAX_SCREENSHOT_DIM = "1600x1600>"
MAX_SAVED_SHOTS = 50
_IMAGE_FORMATS = {
    "webp": ("webp", "webp:-", "image/webp", ["-quality", "85"]),
    "jpeg": ("jpg", "jpg:-", "image/jpeg", ["-quality", "88"]),
    "png": ("png", "png:-", "image/png", []),
}


class GameTestStage(BaseModel, extra="forbid"):
    label: Annotated[str, Field(min_length=1, max_length=80)]
    steps: Annotated[list[GameStep], Field(min_length=1, max_length=32)]
    screenshot: bool = True


def _resolve_godot_bin() -> str:
    configured = os.environ.get("GEMINI_BRIDGE_GODOT_BIN")
    if configured:
        return configured
    found = shutil.which("godot")
    if found:
        return found
    local_bin = Path.home() / ".local/bin/godot"
    if local_bin.is_file():
        return str(local_bin)
    raise FileNotFoundError("Godot binary not found. Set GEMINI_BRIDGE_GODOT_BIN or install godot in PATH.")


def _append_bounded(chunks: list[str], current_len: int, text: str) -> int:
    if not text:
        return current_len
    chunks.append(text)
    current_len += len(text)
    if current_len > MAX_LOG_CHARS * 2:
        joined = "".join(chunks)[-MAX_LOG_CHARS:]
        chunks[:] = [joined]
        return len(joined)
    return current_len


def _tail_text(chunks: list[str], limit: int) -> str:
    if limit <= 0:
        return ""
    text = "".join(chunks)
    if len(text) <= limit:
        return text
    return f"...(truncated {len(text) - limit} chars)...\n" + text[-limit:]


def _terminate_process(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        stop_session(proc)
        return
    if proc.poll() is not None:
        return
    stop_session(proc)


@dataclass
class GodotSession:
    game_session_id: str
    project_path: str
    command: list[str]
    proc: subprocess.Popen
    runtime: LocalRun
    expires_at: float
    runtime_inspector: RuntimeInspector | None = None
    expired: bool = False
    cleaned: threading.Event = field(default_factory=threading.Event)
    input_lock: threading.Lock = field(default_factory=threading.Lock)
    started_at: float = field(default_factory=time.time)
    lock: threading.Lock = field(default_factory=threading.Lock)
    stdout_chunks: list[str] = field(default_factory=list)
    stderr_chunks: list[str] = field(default_factory=list)
    stdout_len: int = 0
    stderr_len: int = 0
    readers: list[threading.Thread] = field(default_factory=list)

    def start_readers(self) -> None:
        def pump(stream, is_stderr: bool) -> None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            try:
                while chunk := stream.read1(4096):
                    text = decoder.decode(chunk, final=False)
                    with self.lock:
                        if is_stderr:
                            self.stderr_len = _append_bounded(self.stderr_chunks, self.stderr_len, text)
                        else:
                            self.stdout_len = _append_bounded(self.stdout_chunks, self.stdout_len, text)
                tail = decoder.decode(b"", final=True)
                if tail:
                    with self.lock:
                        if is_stderr:
                            self.stderr_len = _append_bounded(self.stderr_chunks, self.stderr_len, tail)
                        else:
                            self.stdout_len = _append_bounded(self.stdout_chunks, self.stdout_len, tail)
            finally:
                stream.close()

        for stream, is_err in ((self.proc.stdout, False), (self.proc.stderr, True)):
            if stream is not None:
                t = threading.Thread(target=pump, args=(stream, is_err), daemon=True)
                t.start()
                self.readers.append(t)

    def join_readers(self, timeout: float = 1.0) -> None:
        for t in self.readers:
            t.join(timeout=timeout)

    def snapshot(self, tail_chars: int = 16000) -> dict:
        code = self.proc.poll()
        with self.lock:
            out = _tail_text(self.stdout_chunks, tail_chars)
            err = _tail_text(self.stderr_chunks, tail_chars)
        return {
            "game_session_id": self.game_session_id,
            "pid": self.proc.pid,
            "project_path": self.project_path,
            "running": code is None,
            "interactive": self.runtime.private_display,
            "isolated_user_data": True,
            "runtime_inspection": self.runtime_inspector is not None,
            "expires_at": self.expires_at,
            "timed_out": self.expired,
            "exit_code": code,
            "stdout": out,
            "stderr": err,
        }


class GodotRunner:
    def __init__(self, base) -> None:
        self.base = base
        self._lock = threading.Lock()
        self._sessions: dict[str, GodotSession] = {}

    def spawn(self, project_dir: Path, command: list[str], private_display: bool, lifetime: float,
              locale: str | None = None, inspect_runtime: bool = False) -> GodotSession:
        with self._lock:
            running = sum(1 for s in self._sessions.values() if s.proc.poll() is None)
            if running >= MAX_RUNNING_SESSIONS:
                raise RuntimeError(f"Already running {running} Godot sessions; stop one before starting another.")
            if len(self._sessions) >= MAX_STORED_SESSIONS:
                exited = [sid for sid, s in self._sessions.items() if s.proc.poll() is not None]
                for sid in exited[: len(self._sessions) - MAX_STORED_SESSIONS + 1]:
                    self._sessions.pop(sid, None)

            runtime = LocalRun(self.base, private_display)
            job = None
            try:
                inspector = RuntimeInspector(runtime) if inspect_runtime else None
                if locale:
                    runtime.env.update(LANG=locale + ".UTF-8", LC_ALL=locale + ".UTF-8")
                spawn_cmd = command
                if os.name == "nt":
                    from gemini_bridge.windows_jobs import contained

                    job, spawn_cmd = contained(command)
                    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                else:
                    options = {"start_new_session": True}
                proc = subprocess.Popen(spawn_cmd, cwd=str(project_dir), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env=runtime.env, **options)
                proc.windows_job = job
            except BaseException:
                if job is not None:
                    try:
                        job.Close()
                    except Exception:
                        pass
                runtime.close()
                raise
            sid = secrets.token_urlsafe(8)
            session = GodotSession(sid, str(project_dir), command, proc, runtime, time.time() + lifetime,
                                   runtime_inspector=inspector)
            session.start_readers()
            self._sessions[sid] = session
            def watch():
                try:
                    try:
                        proc.wait(timeout=lifetime)
                    except subprocess.TimeoutExpired:
                        session.expired = True
                        _terminate_process(proc)
                finally:
                    if os.name == "nt":
                        win_job = getattr(proc, "windows_job", None)
                        if win_job is not None:
                            proc.windows_job = None
                            try:
                                win_job.Close()
                            except Exception:
                                pass
                    try:
                        runtime.close()
                    finally:
                        session.cleaned.set()
            threading.Thread(target=watch, daemon=True).start()
        return session

    def get(self, game_session_id: str) -> GodotSession | None:
        with self._lock:
            return self._sessions.get(game_session_id)

    def latest_running(self) -> GodotSession | None:
        with self._lock:
            running = [s for s in self._sessions.values() if s.proc.poll() is None]
            return running[-1] if running else None

    def cleanup_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            _terminate_process(s.proc)
            s.cleaned.wait(3)


def _child_pids(pid: int) -> list[int]:
    """Find immediate child PIDs from /proc so multi-process Godot launches still match."""
    result = [pid]
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return result
    for entry in proc_dir.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                continue
            fields = stat_text[rparen + 2 :].split()
            if len(fields) >= 2 and int(fields[1]) == pid:
                result.append(int(entry.name))
        except OSError:
            continue
    return result


def _window_geometry(wid: str, env: dict[str, str]) -> tuple[int, int] | None:
    res = subprocess.run(["xwininfo", "-id", wid], capture_output=True, text=True, env=env, timeout=3)
    if res.returncode != 0:
        return None
    w_match = re.search(r"Width:\s*(\d+)", res.stdout)
    h_match = re.search(r"Height:\s*(\d+)", res.stdout)
    if not w_match or not h_match:
        return None
    return int(w_match.group(1)), int(h_match.group(1))


def _find_best_window(search_args: list[str], env: dict[str, str]) -> tuple[str, int, int] | None:
    res = subprocess.run(["xdotool", "search", "--onlyvisible", *search_args], capture_output=True, text=True, env=env, timeout=3)
    if res.returncode != 0:
        return None
    best = None
    best_area = 0
    for wid in (line.strip() for line in res.stdout.splitlines() if line.strip()):
        geom = _window_geometry(wid, env)
        if not geom:
            continue
        w, h = geom
        if w < 50 or h < 50:
            continue
        if w * h > best_area:
            best_area = w * h
            best = (wid, w, h)
    return best


def _find_window_for_pid(pid: int, env: dict[str, str]) -> tuple[str, int, int] | None:
    for candidate_pid in _child_pids(pid):
        found = _find_best_window(["--pid", str(candidate_pid)], env)
        if found:
            return found
    return None


def _capture_window_image(window_id: str, env: dict[str, str], fmt: str = "webp") -> bytes:
    _, target_spec, _, extra_args = _IMAGE_FORMATS[fmt]
    cmd = ["import", "-window", window_id, "-resize", MAX_SCREENSHOT_DIM, *extra_args, target_spec]
    res = subprocess.run(cmd, capture_output=True, env=env, timeout=10)
    if res.returncode != 0 or not res.stdout:
        detail = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Failed to capture screenshot: {detail or 'empty image output'}")
    return res.stdout


def cleanup_old_screenshots(output: Path, max_age_seconds: int = 3600, max_count: int = MAX_SAVED_SHOTS) -> int:
    """Remove temporary Godot screenshots older than max_age_seconds or exceeding max_count."""
    if not output.is_dir():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    kept: list[tuple[float, Path]] = []
    for ext in ("webp", "jpg", "png"):
        for path in output.glob(f"shot-*.{ext}"):
            try:
                mtime = path.stat().st_mtime
            except FileNotFoundError:
                continue
            if mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
            else:
                kept.append((mtime, path))
    kept.sort(key=lambda item: item[0])
    for _, stale in kept[:-max_count] if max_count > 0 else kept:
        stale.unlink(missing_ok=True)
        removed += 1
    return removed


def _save_screenshot(output: Path, img_bytes: bytes, explicit_path: Path | None, overwrite: bool, fmt: str = "webp") -> str:
    if explicit_path is not None:
        write_bytes_atomic(explicit_path, img_bytes, overwrite=overwrite)
        return str(explicit_path)

    ext = _IMAGE_FORMATS[fmt][0]
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = output / f"shot-{stamp}-{secrets.token_hex(3)}.{ext}"
    write_bytes_atomic(target, img_bytes, overwrite=False)
    cleanup_old_screenshots(output)
    return str(target)


def _build_download_fields(
    file_path: str,
    download_issuer: str | None,
    create_download_ticket,
    prefix: str = "",
    ttl_seconds: int = 600,
) -> dict:
    if not (download_issuer and create_download_ticket):
        return {}
    ticket = create_download_ticket(file_path, ttl_seconds)
    url = f"{download_issuer}/download/{ticket}"
    url_key = f"{prefix}url" if prefix else "download_url"
    curl_key = f"{prefix}curl" if prefix else "example_curl"
    exp_key = f"{prefix}url_expires_in_seconds" if prefix else "expires_in_seconds"
    return {
        url_key: url,
        exp_key: ttl_seconds,
        curl_key: f'curl -fsSL -o "{Path(file_path).name}" "{url}"',
    }


def _find_shutdown_hooks(mcp, ctx=None):
    if ctx is not None:
        hooks = getattr(ctx, "shutdown", None)
        if isinstance(hooks, list):
            return hooks
    plugins = getattr(getattr(mcp, "permissions", None), "plugins", None)
    hooks = getattr(plugins, "shutdown", None)
    if isinstance(hooks, list):
        return hooks
    frame = inspect.currentframe()
    try:
        caller = frame.f_back.f_back if frame and frame.f_back else None
        candidate = caller.f_locals.get("ctx") if caller else None
        if candidate is not None and getattr(candidate, "mcp", None) is mcp:
            hooks = getattr(candidate, "shutdown", None)
            if isinstance(hooks, list):
                return hooks
    finally:
        del frame
    return None


def add_godot_tools(
    mcp,
    root: Path,
    bridge_dir: Path,
    output: Path,
    download_issuer: str | None = None,
    create_download_ticket=None,
    *,
    ctx=None,
) -> GodotRunner:
    """Register dedicated Godot runner and X11 window screenshot tools."""
    get_path, _ = build_path_guard(root, bridge_dir)
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    mutating = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
    def save_screenshot(data, path, overwrite, fmt):
        return _save_screenshot(output, data, path, overwrite, fmt)

    runner = GodotRunner(bridge_dir / ".runs")
    shutdown_hooks = _find_shutdown_hooks(mcp, ctx=ctx)
    if shutdown_hooks is not None:
        async def _shutdown():
            await asyncio.to_thread(runner.cleanup_all)
            atexit.unregister(runner.cleanup_all)

        shutdown_hooks.append(_shutdown)
    atexit.register(runner.cleanup_all)

    @mcp.tool(annotations=mutating)
    async def run_godot(
        project_path: str,
        args: list[str] = [],
        headless: bool = False,
        timeout_seconds: Annotated[float, Field(ge=1.0, le=300.0)] = 30.0,
        screenshot_after_seconds: Annotated[float | None, Field(ge=0.5, le=60.0)] = None,
        screenshot_format: Literal["webp", "jpeg", "png"] = "webp",
        screenshot_save_path: str | None = None,
        keep_running: bool = False,
        interactive: bool = False,
        locale: Annotated[str | None, Field(pattern=r"^[a-z]{2}_[A-Z]{2}$")] = None,
        inspect_runtime: bool = False,
    ) -> list:
        """Run Godot with disposable user data/settings. Use the returned game_session_id for follow-up tools. For player keys use interactive=true, keep_running=true to open a private virtual window. Add inspect_runtime=true (requires keep_running=true) to query its live tree, node properties and metrics with godot_runtime. Kept sessions expire after 15 minutes or when stopped."""
        project_dir = get_path(project_path)
        if not project_dir.is_dir():
            raise FileNotFoundError(f"Project directory does not exist: {project_dir}")
        for arg in args:
            if arg == "--path" or arg.startswith("--path="):
                raise ValueError("Do not include --path in args; pass project_path instead.")
        explicit_shot_path: Path | None = None
        if screenshot_save_path is not None:
            explicit_shot_path = get_path(screenshot_save_path)
            prepare_write_target(explicit_shot_path, overwrite=True)

        engine_args = args[:args.index("--")] if "--" in args else args
        if interactive and (headless or any(a.split("=", 1)[0] in {
                "--headless", "--display-driver", "--audio-driver",
                "--editor", "-e", "--project-manager"} for a in engine_args)):
            raise ValueError("interactive controls the display/audio drivers and requires a game window.")
        headless = headless or "--headless" in engine_args
        private_display = not headless
        if private_display and not sys.platform.startswith("linux"):
            raise ValueError("Interactive Godot sessions require Linux/Xvfb. Use headless=true here.")
        godot_bin = _resolve_godot_bin()
        cli_args = list(args)
        if headless and "--headless" not in cli_args:
            cli_args.insert(0, "--headless")
        if private_display:
            cli_args = ["--display-driver", "x11", "--audio-driver", "Dummy", *cli_args]
        if inspect_runtime:
            cli_args = inspection_args(cli_args, keep_running)
        command = [godot_bin, "--path", str(project_dir), *cli_args]
        session = await asyncio.to_thread(runner.spawn, project_dir, command, private_display,
                                          900 if keep_running else timeout_seconds, locale, inspect_runtime)
        env = session.runtime.env

        start = time.monotonic()
        timed_out = False
        closed_after_screenshot = False
        img_bytes: bytes | None = None
        screenshot_note: str | None = None
        screenshot_path: str | None = None

        if screenshot_after_seconds is not None and not headless:
            # Wait up to 10s (capped by timeout_seconds) for Godot to open a visible window, then render.
            win_deadline = start + min(timeout_seconds, 10.0)
            win_info = None
            while time.monotonic() < win_deadline:
                if session.proc.poll() is not None:
                    break
                win_info = await asyncio.to_thread(_find_window_for_pid, session.proc.pid, env)
                if win_info is not None:
                    break
                await asyncio.sleep(0.2)

            if session.proc.poll() is None:
                remaining = max(0.0, start + timeout_seconds - time.monotonic())
                render_wait = min(screenshot_after_seconds, remaining)
                end_render = time.monotonic() + render_wait
                while time.monotonic() < end_render:
                    if session.proc.poll() is not None:
                        break
                    await asyncio.sleep(0.2)

                if session.proc.poll() is None:
                    win_info = win_info or await asyncio.to_thread(_find_window_for_pid, session.proc.pid, env)
                    if win_info is not None:
                        wid, w, h = win_info
                        img_bytes = await asyncio.to_thread(_capture_window_image, wid, env, screenshot_format)
                        screenshot_path = await asyncio.to_thread(
                            save_screenshot, img_bytes, explicit_shot_path, True, screenshot_format
                        )
                        screenshot_note = (
                            f"Captured Godot window {wid} ({w}x{h}, {len(img_bytes)} bytes {screenshot_format}) -> {screenshot_path}"
                        )
                    else:
                        screenshot_note = "Godot process stayed alive, but no visible X11 window >= 50x50 was found."

                    if not keep_running:
                        await asyncio.to_thread(_terminate_process, session.proc)
                        closed_after_screenshot = True
            else:
                screenshot_note = "Godot exited before screenshot could be captured."
        elif keep_running:
            await asyncio.sleep(min(1.5, timeout_seconds))
        else:
            deadline = start + timeout_seconds
            while session.proc.poll() is None:
                if time.monotonic() >= deadline:
                    timed_out = True
                    await asyncio.to_thread(_terminate_process, session.proc)
                    break
                await asyncio.sleep(0.15)

        if session.proc.poll() is not None:
            await asyncio.to_thread(session.join_readers, 1.0)

        info = session.snapshot()
        info["elapsed_seconds"] = round(time.monotonic() - start, 2)
        info["timed_out"] = timed_out or session.expired
        if closed_after_screenshot:
            info["closed_after_screenshot"] = True
        if screenshot_note:
            info["screenshot_note"] = screenshot_note
        if screenshot_path and img_bytes is not None:
            info["screenshot_path"] = screenshot_path
            info["screenshot_bytes"] = len(img_bytes)
            info["screenshot_format"] = screenshot_format
            info.update(_build_download_fields(
                screenshot_path,
                download_issuer,
                create_download_ticket,
                prefix="screenshot_",
            ))

        result: list = [json.dumps(info, ensure_ascii=False)]
        if img_bytes is not None:
            result.append(Image(data=img_bytes, format=screenshot_format))
        return result

    @mcp.tool(annotations=read_only)
    async def get_godot_logs(
        game_session_id: str,
        tail_chars: Annotated[int, Field(ge=200, le=64000)] = 16000,
    ) -> dict:
        """Read status and recent stdout/stderr logs for a Godot run started with keep_running=true."""
        session = runner.get(game_session_id)
        if not session:
            raise KeyError(f"Unknown Godot game_session_id: {game_session_id}")
        if session.proc.poll() is not None:
            await asyncio.to_thread(session.join_readers, 0.5)
        return session.snapshot(tail_chars=tail_chars)

    @mcp.tool(annotations=mutating)
    async def stop_godot(game_session_id: str) -> dict:
        """Terminate a running Godot session started with keep_running=true and return its final logs."""
        session = runner.get(game_session_id)
        if not session:
            raise KeyError(f"Unknown Godot game_session_id: {game_session_id}")
        await asyncio.to_thread(_terminate_process, session.proc)
        await asyncio.to_thread(session.cleaned.wait, 3)
        await asyncio.to_thread(session.join_readers, 1.0)
        return session.snapshot()

    @mcp.tool(annotations=mutating)
    async def capture_screenshot(
        game_session_id: str,
        format: Literal["webp", "jpeg", "png"] = "webp",
        save_path: str | None = None,
        overwrite: bool = False,
    ) -> list:
        """Capture a live private Godot session by its ID."""
        session = runner.get(game_session_id)
        if not session or session.proc.poll() is not None or not session.runtime.private_display:
            raise ValueError("Start a live interactive Godot session before capturing it.")
        env = session.runtime.env
        found = await asyncio.to_thread(_find_window_for_pid, session.proc.pid, env)
        if not found:
            raise RuntimeError("The private game has no visible window.")
        window_id, w, h = found
        target_desc = f"Godot session {game_session_id} window {window_id} ({w}x{h})"
        img_bytes = await asyncio.to_thread(_capture_window_image, window_id, env, format)
        explicit_path = get_path(save_path) if save_path is not None else None
        saved_to = await asyncio.to_thread(save_screenshot, img_bytes, explicit_path, overwrite, format)

        meta = {
            "target": target_desc,
            "format": format,
            "bytes": len(img_bytes),
            "saved_to": saved_to,
            **_build_download_fields(
                saved_to,
                download_issuer,
                create_download_ticket,
            ),
        }
        return [json.dumps(meta, ensure_ascii=False), Image(data=img_bytes, format=format)]

    @mcp.tool(annotations=mutating)
    async def godot_input(game_session_id: str, steps: Annotated[list[GameStep], Field(min_length=1, max_length=32)],
                          screenshot: bool = True, format: Literal["webp", "jpeg", "png"] = "webp") -> list:
        """Play a bounded sequence in this live private game only. Arrows move/navigate, menu=Escape, confirm=Z, cancel=X. hold_ms and after_ms control timing; wait uses only after_ms. Returns a screenshot and one-time download URL by default. Start with run_godot(interactive=true,keep_running=true)."""
        session = runner.get(game_session_id)
        if session is None:
            raise ValueError("Unknown Godot game_session_id.")
        take = (lambda wid, env: _capture_window_image(wid, env, format)) if screenshot else None
        meta, data = await asyncio.to_thread(play, session, steps, _find_window_for_pid, take)
        if data is None:
            return [json.dumps(meta)]
        path = await asyncio.to_thread(save_screenshot, data, None, False, format)
        meta.update(saved_to=path, bytes=len(data), format=format)
        meta.update(_build_download_fields(path, download_issuer, create_download_ticket))
        return [json.dumps(meta, ensure_ascii=False), Image(data=data, format=format)]

    @mcp.tool(annotations=mutating)
    async def run_godot_sequence(
        project_path: str,
        stages: Annotated[list[GameTestStage], Field(min_length=1, max_length=4)],
        args: list[str] = [],
        format: Literal["webp", "jpeg", "png"] = "webp",
        keep_running: bool = False,
        locale: Annotated[str | None, Field(pattern=r"^[a-z]{2}_[A-Z]{2}$")] = None,
    ) -> list:
        """Run one private Godot game, execute up to four ordered input stages, and optionally capture each checkpoint in one call. Use for known menu/gameplay tests instead of separate run_godot and godot_input calls. Total input is limited to 40 repetitions and 25 seconds. Returns stage results, images and final logs; on failure stops the game. Set keep_running=true only to continue interacting afterward."""
        all_steps = [step for stage in stages for step in stage.steps]
        taps = sum(step.repeat for step in all_steps)
        millis = sum(step.repeat * (step.after_ms + (0 if step.action == "wait" else step.hold_ms)) for step in all_steps)
        if taps > 40 or millis > 25_000:
            raise ValueError("Sequence exceeds the 40 repetitions or 25 seconds input limit.")
        start = await run_godot(project_path=project_path, args=args, interactive=True,
                                keep_running=True, locale=locale)
        game_session_id = json.loads(start[0])["game_session_id"]
        stage_results = []
        images = []
        completed = False
        try:
            for stage in stages:
                result = await godot_input(game_session_id=game_session_id, steps=stage.steps,
                                           screenshot=stage.screenshot, format=format)
                stage_results.append({"label": stage.label, **json.loads(result[0])})
                images.extend(result[1:])
            completed = True
        finally:
            if not keep_running or not completed:
                final = await stop_godot(game_session_id)
            else:
                final = await get_godot_logs(game_session_id)
        return [json.dumps({"game_session_id": game_session_id, "stages": stage_results,
                            "final": final}, ensure_ascii=False), *images]

    def publish_clip_file(data, fmt):
        saved = save_screenshot(data, None, False, fmt)
        return {"path": saved, "format": fmt, "bytes": len(data),
                **_build_download_fields(saved, download_issuer, create_download_ticket)}
    add_clip(mcp, runner, _find_window_for_pid, publish_clip_file)
    add_runtime_tool(mcp, runner)
    return runner
