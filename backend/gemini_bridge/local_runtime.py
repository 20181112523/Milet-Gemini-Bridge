"""Per-invocation local game/test environment; these are trusted project programs, not a sandbox."""
import contextlib
import os
import secrets
import select
import shutil
import struct
import signal
import sys
import subprocess
import tempfile
import threading
from pathlib import Path


def desktop_env():
    if os.name == "nt":
        from .windows_jobs import environment
        return environment()
    # Choose what a child needs, rather than trying to enumerate service secrets.
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
           "DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "PULSE_SERVER") if k in os.environ}
    env["PATH"] = os.environ.get("PATH", os.defpath)
    env.setdefault("DISPLAY", ":0")
    if "XAUTHORITY" not in env and (Path.home() / ".Xauthority").is_file():
        env["XAUTHORITY"] = str(Path.home() / ".Xauthority")
    return env


def reap_dead_dirs(base):
    """A killed service cannot run finally blocks; never touch another live instance's runs."""
    if base.is_dir():
        for folder in base.glob("run-*-*"):
            pid = folder.name.split("-", 2)[1]
            if pid.isdecimal():
                try:
                    if os.name == "nt":
                        import win32api
                        import pywintypes
                        try:
                            win32api.OpenProcess(0x1000, False, int(pid)).Close()
                        except pywintypes.error as exc:
                            if exc.winerror == 87:
                                raise ProcessLookupError from exc
                    else:
                        os.kill(int(pid), 0)
                except ProcessLookupError:
                    shutil.rmtree(folder, ignore_errors=True)
                except PermissionError:
                    continue


def signal_session(proc, sig):
    if sys.platform.startswith("linux"):
        subprocess.run(["pkill", "-"+sig.name[3:], "-s", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass


def stop_session(proc):
    """Gate children (notably GNU timeout) may create their own process groups in the session."""
    if os.name == "nt":
        job = getattr(proc, "windows_job", None)
        if job is not None:
            proc.windows_job = None
            try:
                job.Close()
            except Exception:
                pass
        elif proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=2)
        return
    if proc.poll() is not None:
        return
    signal_session(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=1.2)
    except subprocess.TimeoutExpired:
        pass
    signal_session(proc, signal.SIGKILL)
    proc.wait(timeout=3)


class LocalRun:
    def __init__(self, base, private_display=False):
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.dir = Path(tempfile.mkdtemp(prefix=f"run-{os.getpid()}-", dir=base))
        self.env = desktop_env()
        self.display = None
        self.private_display = private_display
        self._closed = False
        self._lock = threading.Lock()
        try:
            for label in ("DATA", "CONFIG", "CACHE", "STATE"):
                path = self.dir / label.lower()
                path.mkdir(mode=0o700)
                self.env[f"XDG_{label}_HOME"] = str(path)
            if private_display:
                self._start_display()
        except BaseException:
            self.close()
            raise

    def _start_display(self):
        if not sys.platform.startswith("linux"):
            raise ValueError("Private game recording requires Linux.")
        # Let Xvfb allocate its display atomically. A wildcard *record* lets Xlib
        # find this random cookie before the display number is known. The file is private.
        auth = self.dir / "Xauthority"
        fields = (b"", b"", b"MIT-MAGIC-COOKIE-1", secrets.token_bytes(16))
        auth.write_bytes(struct.pack(">H", 65535) + b"".join(struct.pack(">H", len(v)) + v for v in fields))
        auth.chmod(0o600)
        self.env.pop("WAYLAND_DISPLAY", None)
        self.env.pop("PULSE_SERVER", None)
        self.env["XAUTHORITY"] = str(auth)
        self.display = subprocess.Popen(
            ["Xvfb", "-displayfd", "1", "-auth", str(auth), "-nolisten", "tcp", "-noreset",
             "-screen", "0", "1920x1080x24"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=self.env, start_new_session=True)
        if not select.select([self.display.stdout], [], [], 5)[0]:
            raise RuntimeError("Private X11 display did not start in 5 seconds.")
        number = self.display.stdout.readline(12).strip()
        self.display.stdout.close()
        if not number.isdigit():
            raise RuntimeError("Could not allocate a private X11 display.")
        self.env["DISPLAY"] = ":" + number.decode("ascii")
        subprocess.run(["xdpyinfo"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                       timeout=3, check=True, env=self.env)

    def close(self):
        with self._lock:
            if self._closed:
                return
            try:
                if self.display is not None:
                    try:
                        if self.display.stdout is not None and not self.display.stdout.closed:
                            self.display.stdout.close()
                    except OSError:
                        pass
                    if self.display.poll() is None:
                        try:
                            self.display.terminate()
                            try:
                                self.display.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                self.display.kill()
                                with contextlib.suppress(subprocess.TimeoutExpired):
                                    self.display.wait(timeout=2)
                        except OSError:
                            pass
                try:
                    shutil.rmtree(self.dir, ignore_errors=True)
                except OSError:
                    pass
            finally:
                self._closed = True
