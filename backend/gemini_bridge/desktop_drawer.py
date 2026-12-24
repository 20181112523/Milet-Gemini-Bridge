"""One persistent WebView2 drawer shared by the taskbar and Gemini window."""

import ctypes
import json
import logging
import math
import threading
import time
from .native_glass import Backdrop, round_window
from .drawer_motion import animate, animations_enabled, opacity

log = logging.getLogger(__name__)


def drawer_rect(work, anchor, scale, height):
    left, top, right, bottom = work
    pad = round(8 * scale)
    w = min(round(504 * scale), right - left - 2 * pad)
    h = min(round(max(80, min(680, height)) * scale), bottom - top - 2 * pad)
    a, b, c, d = anchor
    x = min(max((a + c - w) // 2, left + pad), right - pad - w)
    above = b - top > bottom - d
    y = b - h - pad if above else d + pad
    return x, min(max(y, top + pad), bottom - pad - h), w, h


class DrawerHost:
    def __init__(self, wake):
        self.wake = wake
        self.window = None
        self.hwnd = None
        self.taskbar = None
        self.anchor = None
        self.origin = None
        self.source = None
        self.tab = "settings"
        self.height = 480
        self.owner = None
        self.lock = threading.RLock()
        self.transition = threading.Lock()
        self.backdrop = Backdrop()
        self.glass_visible = False
        self.clip = None
        self._resize_gen = 0
        self._target_rect = None

    def _on_ui(self, callback):
        from System import Action

        form = self.window.native
        if form.InvokeRequired:
            form.Invoke(Action(callback))
        else:
            callback()

    def _glass(self, enabled):
        self.glass_visible = enabled
        try:
            import win32gui as gui
            from .desktop_island import desktop_theme

            def update():
                if not self.glass_visible or not self.owner:
                    self.backdrop.close()
                    return
                x, y, right, bottom = gui.GetWindowRect(self.hwnd)
                dpi = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(self.hwnd)) or 96
                self.backdrop.show(
                    self.hwnd, (x, y), (right - x, bottom - y), 0, round(8 * dpi / 96), desktop_theme()
                )

            # Win32 requires the creating thread to destroy the blur window.
            self._on_ui(update)
        except Exception:
            log.exception("Could not update drawer backdrop")
        opacity(self.window, 0.88 if enabled and self.backdrop.hwnd else 1.0)

    def request(self, tab="settings", anchor=None, owner="menu", toggle=False, origin=None, source=None):
        with self.lock:
            if toggle and self.owner == owner and (owner != "island" or self.tab == tab):
                self.dismiss()
                return
            if self.source:
                self.source.ready.set()
            self.source = source
            self.owner = owner
            self.tab = tab
            self.anchor = anchor
            # Only the taskbar uses its live status dot by default. An island
            # without a provider falls back to its own anchor's center.
            self.origin = origin
            if owner == "island" and origin is None:
                self.origin = lambda: None
            self.taskbar.pinned = True
            self.wake.set()
            if self.window:
                threading.Thread(target=self.present, daemon=True).start()

    def outside_press(self, point):
        """Ignore notification details, the drawer and Bridge's own controls/dialogs."""
        import os
        import win32gui as gui
        import win32process

        with self.lock:
            if self.owner in (None, "notification") or not self.hwnd or not gui.IsWindowVisible(self.hwnd):
                return
            x, y = point
            left, top, right, bottom = gui.GetWindowRect(self.hwnd)
            if left <= x < right and top <= y < bottom:
                return
            hit = gui.WindowFromPoint(point)
            if hit and win32process.GetWindowThreadProcessId(hit)[1] == os.getpid():
                return
            self.dismiss()

    def dismiss(self):
        with self.lock:
            if self.owner is None:
                return
            self.owner = None
            self.taskbar.handoff = None
            if not self.window:
                self._finish_close()
                return
            threading.Thread(target=self._close, daemon=True).start()

    def _finish_close(self):
        with self.lock:
            if self.owner is None:
                self.origin = None
                if self.source:
                    self.source.ready.set()
                    self.source = None
                self.taskbar.pinned = False

    def _close(self):
        import win32gui as gui

        with self.transition:
            if self.owner:
                return
            if not self.hwnd or not gui.IsWindowVisible(self.hwnd):
                self._finish_close()
                return
            try:
                self._resize_gen += 1
                self._target_rect = None
                self._glass(False)
                if self.anchor and animations_enabled():
                    animate(self.window, self.anchor, self.taskbar, False, self.origin, self.source)
            except Exception:
                log.exception("Drawer close animation failed")
            finally:
                try:
                    self.window.hide()
                    self.window.run_js("window.__bridgeSuspend?.()")
                finally:
                    self._finish_close()

    def _apply_rect(self, hwnd, rect, scale):
        import win32con as c
        import win32gui as gui

        gui.SetWindowPos(hwnd, c.HWND_TOPMOST, *rect, c.SWP_NOACTIVATE)
        # Prefer Windows 11 native anti-aliased DWM rounded corners (DWMWCP_ROUND=2);
        # fall back to GDI region clipping only if DWM corner preference is unsupported (Win10).
        pref = ctypes.c_int(2)
        dwm_ok = False
        try:
            dwm = ctypes.windll.dwmapi
            dwm.DwmSetWindowAttribute.argtypes = (
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.c_uint,
            )
            dwm.DwmSetWindowAttribute.restype = ctypes.c_long
            dwm_ok = dwm.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd), 33, ctypes.byref(pref), ctypes.sizeof(pref)
            ) == 0
        except Exception:
            dwm_ok = False
        if not dwm_ok:
            clip = (rect[2], rect[3], round(10 * scale))
            if clip != self.clip and round_window(hwnd, *clip):
                self.clip = clip

    def fit(self, height):
        import win32api
        import win32con as c
        import win32gui as gui

        if not self.hwnd or self.owner is None:
            return
        self.height = min(680, max(80, int(height)))
        hwnd = self.hwnd
        anchor = self.anchor
        if anchor is None:
            from .desktop_island import cursor_pos

            bar = gui.FindWindow(None, "Gemini Bridge Taskbar")
            if bar and gui.IsWindowVisible(bar):
                anchor = gui.GetWindowRect(bar)
            else:
                point = cursor_pos(gui) or (0, 0)
                anchor = (*point,) * 2
            self.anchor = anchor
        monitor = win32api.MonitorFromPoint((anchor[0], anchor[1]), c.MONITOR_DEFAULTTONEAREST)
        work = win32api.GetMonitorInfo(monitor)["Work"]
        scale = (ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(hwnd)) or 96) / 96
        rect = drawer_rect(work, anchor, scale, self.height)
        if self.source:
            # Expand up and left from the notification, keeping its lower edge.
            x, _, w, h = rect
            pad = round(8 * scale)
            x = min(max(anchor[2] - w, work[0] + pad), work[2] - pad - w)
            rect = x, min(max(anchor[3] - h, work[1] + pad), work[3] - pad - h), w, h

        # 已经停在目标位置且前端重复上报同一高度时直接忽略，避免逐帧重启缩放动画
        if self._target_rect == rect and gui.IsWindowVisible(hwnd):
            cx, cy, cr, cb = gui.GetWindowRect(hwnd)
            if max(abs(a - b) for a, b in zip((cx, cy, cr - cx, cb - cy), rect)) < 4:
                return

        can_animate = (
            self.glass_visible
            and animations_enabled()
            and gui.IsWindowVisible(hwnd)
        )
        self._target_rect = rect
        if can_animate:
            cx, cy, cr, cb = gui.GetWindowRect(hwnd)
            start = (cx, cy, cr - cx, cb - cy)
            if max(abs(a - b) for a, b in zip(start, rect)) >= 4:
                self._resize_gen += 1
                gen = self._resize_gen

                def glide():
                    dur = 0.18
                    t0 = time.perf_counter()
                    radius = round(8 * scale)
                    inset = math.ceil(radius * (1 - math.sqrt(0.5))) + 1
                    while True:
                        if gen != self._resize_gen or self.owner is None or not self.glass_visible:
                            return
                        t = min(1.0, (time.perf_counter() - t0) / dur)
                        p = 1.0 - (1.0 - t) ** 3
                        cur = tuple(round(s + (e - s) * p) for s, e in zip(start, rect))

                        def step(box=cur, done=(t >= 1.0)):
                            if gen != self._resize_gen or self.owner is None:
                                return
                            self._apply_rect(hwnd, box, scale)
                            bhwnd = self.backdrop.hwnd
                            if bhwnd and gui.IsWindow(bhwnd):
                                bx, by, bw, bh = box[0] + inset, box[1] + inset, box[2] - 2 * inset, box[3] - 2 * inset
                                if bw > 0 and bh > 0:
                                    gui.SetWindowPos(bhwnd, hwnd, bx, by, bw, bh, c.SWP_NOACTIVATE)
                                    if done:
                                        round_window(bhwnd, bw, bh, max(0, radius - inset))

                        try:
                            self._on_ui(step)
                        except Exception:
                            return
                        if t >= 1.0:
                            if gen == self._resize_gen and self.glass_visible:
                                self._glass(True)
                            return
                        time.sleep(1 / 60)

                threading.Thread(target=glide, daemon=True).start()
                return

        self._resize_gen += 1
        self._on_ui(lambda: self._apply_rect(hwnd, rect, scale))
        if self.glass_visible:
            self._glass(True)

    def present(self):
        with self.transition:
            if not self.owner or not self.window:
                return
            source = self.source
            try:
                import win32gui as gui

                if not self.hwnd:
                    self.hwnd = self.window.native.Handle.ToInt64()
                tab = json.dumps(self.tab)
                opening = (bool(source) or not gui.IsWindowVisible(self.hwnd)) and animations_enabled()
                # Style changes send synchronous messages. Run on the WebView's
                # thread so its resource callbacks can acquire the GIL at startup.
                self._on_ui(lambda: opacity(self.window, 0.0 if opening else 1.0))
                self.window.run_js(f"window.__bridgeTab={tab};window.__bridgeOpen?.(window.__bridgeTab)")
                self.fit(self.height)
                self.window.show()
                self.window.restore()
                if opening and self.anchor:
                    animate(self.window, self.anchor, self.taskbar, True, self.origin, source)
            except Exception:
                log.exception("Could not present Bridge drawer")
                self.window.show()
            finally:
                if source:
                    source.ready.set()
                self.taskbar.handoff = None
                self._glass(True)
