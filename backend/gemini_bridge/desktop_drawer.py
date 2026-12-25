"""One persistent WebView2 drawer shared by the taskbar and Gemini window."""

import ctypes
import json
import logging
import threading
from .native_glass import Backdrop, round_window
from .drawer_motion import animate, animations_enabled, capture, opacity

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
        # Last painted frame per tab: (logical height, client size, image). The
        # unfold animation can then start immediately without a blocking capture.
        self._frames = {}
        self._active_tab = None
        self._refresh_gen = 0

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
            self._active_tab = None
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
                self._active_tab = None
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
                self._refresh_gen += 1
                self._target_rect = None
                self._glass(False)
                if self.anchor and animations_enabled():
                    animate(
                        self.window, self.anchor, self.taskbar, False,
                        self.origin, self.source,
                    )
            except Exception:
                log.exception("Could not prepare drawer close")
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

    def fit(self, height, tab=None):
        import win32api
        import win32con as c
        import win32gui as gui

        if not self.hwnd or self.owner is None:
            return
        if isinstance(tab, str) and tab:
            self._active_tab = tab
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

        if self._target_rect == rect:
            self._schedule_frame_refresh(self._active_tab or self.tab)
            return

        self._resize_gen += 1
        self._target_rect = rect
        self._on_ui(lambda: self._apply_rect(hwnd, rect, scale))
        if self.glass_visible:
            self._glass(True)
        self._schedule_frame_refresh(self._active_tab or self.tab)

    def _schedule_frame_refresh(self, tab):
        if not tab or not self.hwnd or not self.owner or not self.window:
            return
        try:
            import win32gui as gui

            if not gui.IsWindowVisible(self.hwnd):
                return
        except Exception:
            return
        with self.lock:
            self._refresh_gen += 1
            gen = self._refresh_gen

        def worker():
            import time
            import win32gui as gui

            # Let the dashboard data arrive and the WebView2 surface settle.
            time.sleep(0.32)
            try:
                with self.lock:
                    if gen != self._refresh_gen or not self.owner or not self.hwnd or not self.window:
                        return
                    if not gui.IsWindowVisible(self.hwnd):
                        return
                    if (self._active_tab or self.tab) != tab:
                        return
                    height = self.height
                    size = tuple(gui.GetClientRect(self.hwnd)[2:])
                frame = capture(self.window)
                if frame is None:
                    return
                with self.lock:
                    if gen != self._refresh_gen or not self.owner or not self.hwnd:
                        return
                    if (self._active_tab or self.tab) != tab:
                        return
                    if size != tuple(gui.GetClientRect(self.hwnd)[2:]):
                        return
                    self._frames[tab] = (height, size, frame)
                    if len(self._frames) > 6:
                        self._frames.pop(next(iter(self._frames)))
            except Exception:
                pass

        import threading

        threading.Thread(
            target=worker, name="BridgeDrawerFrame", daemon=True
        ).start()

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
                opening = (
                    bool(source) or not gui.IsWindowVisible(self.hwnd)
                ) and animations_enabled()
                card = None
                if opening and self.anchor:
                    cached = self._frames.get(self.tab)
                    if cached:
                        cached_height, _, cached_frame = cached
                        try:
                            # Restore the last settled height before the unfold
                            # starts so the cached frame and window match.
                            self.fit(cached_height, self.tab)
                            card = cached_frame
                        except Exception:
                            card = None
                if opening:
                    # Style changes send synchronous messages. Run on the WebView's
                    # thread so its resource callbacks can acquire the GIL at startup.
                    self._on_ui(lambda: opacity(self.window, 0.0))
                self.window.run_js(
                    f"window.__bridgeTab={tab};window.__bridgeOpen?.(window.__bridgeTab)"
                )
                self.window.show()
                self.window.restore()
                if opening and self.anchor:
                    animate(
                        self.window, self.anchor, self.taskbar, True,
                        self.origin, source, card=card,
                    )
            except Exception:
                log.exception("Could not present Bridge drawer")
                self.window.show()
            finally:
                if source:
                    source.ready.set()
                self.taskbar.handoff = None
                self._glass(True)
