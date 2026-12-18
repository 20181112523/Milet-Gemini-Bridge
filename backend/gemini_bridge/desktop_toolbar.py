"""Non-activating WebView2 surface for the shared Gemini toolbar."""

import ctypes
import json
import logging
import re
import threading
import time
import uuid

from .control_store import CHAT_PATH


log = logging.getLogger(__name__)
HOME = re.compile(r"/(?:u/\d+/)?(?:app/?)?")
# Rare chroma key for LWA_COLORKEY so WinForms never exposes an opaque black sheet
# when DWM glass is unavailable or overridden on a layered window.
TRANSPARENCY_KEY_RGB = (1, 0, 1)
TRANSPARENCY_KEY_COLORREF = (
    TRANSPARENCY_KEY_RGB[0]
    | (TRANSPARENCY_KEY_RGB[1] << 8)
    | (TRANSPARENCY_KEY_RGB[2] << 16)
)


def dwm_transparency_available() -> bool:
    """Return True only when DWM glass transparency is enabled and safe to use."""
    try:
        dwm_enabled = ctypes.c_int(0)
        if ctypes.windll.dwmapi.DwmIsCompositionEnabled(ctypes.byref(dwm_enabled)):
            return False
        if not dwm_enabled.value:
            return False
        user = ctypes.windll.user32
        if user.GetSystemMetrics(0x1000):  # SM_REMOTESESSION
            return False
        contrast = (ctypes.c_uint32 * 4)()
        contrast[0] = 8 + ctypes.sizeof(ctypes.c_void_p)
        if (
            user.SystemParametersInfoW(0x42, contrast[0], ctypes.byref(contrast), 0)
            and contrast[1] & 1
        ):
            return False
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                if not winreg.QueryValueEx(key, "EnableTransparency")[0]:
                    return False
        except OSError:
            pass
        return True
    except (AttributeError, OSError):
        return False


def _clip_window_region(hwnd: int, box):
    """Clip hwnd to a rounded capsule rect (x1, y1, x2, y2), empty rect, or None to clear."""
    if not hwnd:
        return False
    gdi = ctypes.windll.gdi32
    user = ctypes.windll.user32
    if box is None:
        return bool(user.SetWindowRgn(ctypes.c_void_p(hwnd), None, 1))
    x1, y1, x2, y2 = box
    if x2 <= x1 or y2 <= y1:
        gdi.CreateRectRgn.restype = ctypes.c_void_p
        region = ctypes.c_void_p(gdi.CreateRectRgn(0, 0, 0, 0))
    else:
        diameter = max(2, min(x2 - x1, y2 - y1))
        gdi.CreateRoundRectRgn.restype = ctypes.c_void_p
        region = ctypes.c_void_p(
            gdi.CreateRoundRectRgn(x1, y1, x2 + 1, y2 + 1, diameter, diameter)
        )
    if not region:
        return False
    if user.SetWindowRgn(ctypes.c_void_p(hwnd), region, 1):
        return True
    gdi.DeleteObject(region)
    return False


class ToolbarHost:
    def __init__(self, island, api, wake):
        self.island = island
        self.api = api
        self.wake = wake
        self.window = self.hwnd = self.frame = None
        self.ready = False
        self.failed = False
        self.scene = self.viewport = self.departure_end = None
        self.clip_box = ()
        self.serial = 0
        self.interactive = False
        self.lock = threading.Lock()
        self.pending = {}
        self.sent = None
        self.chat = None

    def dashboard(self, request):
        client = self.island.visible_client
        chat = self.chat
        path = chat[1] if client and chat and client == chat[0] else None
        if path:
            request = {**request, "chatPath": path}
        reply = self.api._dispatch(request)
        if reply.get("ok"):
            reply["data"]["desktopChatPath"] = path
        return reply

    def create(self, webview, url):
        self.window = webview.create_window(
            "Gemini Bridge Island",
            url=url + "&toolbar=1",
            js_api=ToolbarApi(self),
            width=520,
            height=37,
            min_size=(1, 1),
            resizable=False,
            frameless=True,
            easy_drag=False,
            focus=False,
            hidden=True,
            shadow=False,
        )

    def _apply_clip(self, box):
        if not self.hwnd or box == self.clip_box:
            return
        if _clip_window_region(self.hwnd, box):
            self.clip_box = box

    def initialize_window(self):
        import win32con as c
        import win32gui as gui

        form = getattr(self.window, "native", None)
        try:
            if not dwm_transparency_available():
                self.failed = True
                self.ready = False
                if form is not None:
                    form.Hide()
                log.warning(
                    "DWM transparency unavailable for Gemini toolbar; falling back to native island"
                )
                return

            from System.Drawing import Color
            from System.Windows.Forms import Timer

            hwnd = form.Handle.ToInt64()
            # Set this after navigation. pywebview's transparent=True also
            # activates a hidden form on navigation, stealing Gemini's focus.
            # Pair a non-UI chroma key with LWA_COLORKEY | LWA_ALPHA so that
            # even if DWM glass stops honoring DwmExtendFrameIntoClientArea on
            # a layered window, the backdrop stays keyed out instead of turning
            # into an opaque black rectangle over Gemini.
            form.BackColor = Color.FromArgb(*TRANSPARENCY_KEY_RGB)
            form.webview.DefaultBackgroundColor = Color.Transparent
            margins = (ctypes.c_int * 4)(-1, -1, -1, -1)
            if ctypes.windll.dwmapi.DwmExtendFrameIntoClientArea(
                ctypes.c_void_p(hwnd), margins
            ):
                raise OSError("DWM transparency unavailable")
            style = gui.GetWindowLong(hwnd, c.GWL_EXSTYLE)
            gui.SetWindowLong(
                hwnd,
                c.GWL_EXSTYLE,
                (
                    style
                    | c.WS_EX_TOOLWINDOW
                    | c.WS_EX_LAYERED
                    | c.WS_EX_TRANSPARENT
                    | 0x08000000
                )
                & ~c.WS_EX_APPWINDOW,
            )
            gui.SetLayeredWindowAttributes(
                hwnd,
                TRANSPARENCY_KEY_COLORREF,
                255,
                c.LWA_COLORKEY | c.LWA_ALPHA,
            )
            self.pointer_timer = Timer()
            self.pointer_timer.Interval = 15
            self.pointer_timer.Tick += self._pointer
            self.hwnd = hwnd
            # Clip to an empty region until JS reports the capsule bounds so the
            # full-window overlay can never flash opaque over Gemini.
            self._apply_clip((0, 0, 0, 0))
            self.ready = True
        except Exception:
            self.failed = True
            self.ready = False
            if form is not None:
                try:
                    form.Hide()
                except Exception:
                    pass
            log.exception("Could not initialize Gemini toolbar")

    def _pointer(self, *_):
        import win32con as c
        import win32gui as gui

        frame = self.frame
        inside = bool(frame and capsule_contains(frame[0], gui.GetCursorPos()))
        if inside == self.interactive:
            return
        style = gui.GetWindowLong(self.hwnd, c.GWL_EXSTYLE)
        gui.SetWindowLong(
            self.hwnd,
            c.GWL_EXSTYLE,
            style & ~c.WS_EX_TRANSPARENT if inside else style | c.WS_EX_TRANSPARENT,
        )
        self.interactive = inside

    def _send(self, viewport, layout):
        from System import Action
        import win32con as c
        import win32gui as gui

        generation = self.serial

        def present():
            if generation != self.serial or not self.ready:
                return
            form = self.window.native
            try:
                if viewport is None:
                    self.pointer_timer.Stop()
                    self._apply_clip((0, 0, 0, 0))
                    form.Hide()
                else:
                    if layout and layout.get("depart"):
                        self._apply_clip(None)
                    elif layout and layout.get("reset"):
                        self._apply_clip((0, 0, 0, 0))
                    x, y, w, h = (round(v) for v in viewport)
                    gui.SetWindowPos(
                        self.hwnd, c.HWND_TOPMOST, x, y, w, h, c.SWP_NOACTIVATE
                    )
                    if not form.Visible:
                        form.Show()
                        self.pointer_timer.Start()
                self._pointer()
                # Never wait for JS on the tracking thread or the WinForms loop.
                form.webview.ExecuteScriptAsync(
                    "window.__bridgeLayout(" + json.dumps(layout) + ")"
                )
            except Exception:
                self.failed = True
                self.ready = False
                form.Hide()
                log.exception("Could not present Gemini toolbar")

        self.window.native.BeginInvoke(Action(present))

    def clip_capsule(self, generation, box):
        from System import Action

        if not self.ready or not self.window or generation != self.serial:
            return

        def update():
            if generation != self.serial or not self.ready or self.departure_end:
                return
            self._apply_clip(box)

        self.window.native.BeginInvoke(Action(update))

    def follow(self, rect, scale, dock, field_width, motion):
        island = self.island
        if self.failed:
            return
        if not self.ready:
            self.wake.set()
            return
        left, top, right, bottom = rect
        # Keep the WebView on the client's monitor and DPI. Only extend the
        # canvas to the taskbar while minimizing, never during normal use.
        viewport = (left, top, right - left, bottom - top)
        content = island.rect[0]
        ax, ay = island.anchor
        width = max(
            1, min(field_width / scale if dock else 680, (right - content) / scale - 24)
        )
        dest = dock[0] if dock else (bottom - top) * ay
        layout = dict(
            home=not dock,
            cx=(content - left + (right - content) * ax) / scale,
            top=max(0, min(dest, bottom - top - 40 * scale)) / scale,
            left=(content - left) / scale + 12,
            right=(right - left) / scale - 12,
            width=width,
            above=bool(dock and not dock[1]),
            motion=motion,
        )
        scene = (viewport, scale, island.checked, layout)
        if self.scene == scene and not self.departure_end:
            return
        reset = (
            not self.scene
            or self.scene[1:3] != (scale, island.checked)
            or bool(self.departure_end)
        )
        if reset:
            self.frame = self.chat = None
        self.departure_end = None
        self.scene, self.viewport = scene, viewport
        self.serial += 1
        self._send(viewport, dict(layout, id=self.serial, reset=reset))

    def hide(self, minimized=False):
        if not self.scene:
            return
        dot = self.island.taskbar_dot()
        now = time.monotonic()
        if self.departure_end and now < self.departure_end:
            return
        self.frame = self.chat = None
        self.serial += 1
        if minimized and dot and not self.departure_end:
            x, y, w, h = self.viewport
            left, top = min(x, dot[0]), min(y, dot[1])
            width, height = max(x + w, dot[0] + 1) - left, max(y + h, dot[1] + 1) - top
            scale = self.scene[1]
            self.departure_end = now + 0.42
            self._send(
                (left, top, width, height),
                dict(
                    depart=True,
                    x=(dot[0] - left) / scale,
                    y=(dot[1] - top) / scale,
                    offsetX=(x - left) / scale,
                    offsetY=(y - top) / scale,
                ),
            )
            return
        self.scene = self.viewport = self.departure_end = None
        self._send(None, None)


def capsule_contains(rect, point):
    x, y, w, h = rect
    px, py = point
    radius = min(w, h) / 2
    nearest = min(x + w - radius, max(x + radius, px))
    return (px - nearest) ** 2 + (py - y - h / 2) ** 2 <= radius**2


class ToolbarApi:
    """Narrow IPC surface. Never accept a target window or input text from JS."""

    def __init__(self, host):
        self._host = host

    def toolbar_ready(self):
        from System import Action

        # pywebview dispatches JS calls on worker threads. SetWindowLong sends
        # synchronous style messages, so never call it while the form thread
        # may be waiting for Python to start the next bridge callback.
        host = self._host
        host.window.native.BeginInvoke(Action(host.initialize_window))

    def toolbar_bounds(self, generation, left, top, width, height, dot):
        host = self._host
        scene = host.scene
        if not scene or generation != host.serial or host.departure_end:
            return
        (x, y, w, h), scale, _, layout = scene
        if not (0 < width <= w / scale + 48 and 0 < height < 120):
            return
        rect = (
            x + round(scale * left),
            y + round(scale * top),
            round(width * scale),
            round(height * scale),
        )
        host.frame = (rect, layout["home"])
        host.island.dot_center = (x + round(scale * dot), rect[1] + rect[3] // 2)
        pad = max(2, round(4 * scale))
        clip_box = (
            max(0, round(scale * left) - pad),
            max(0, round(scale * top) - pad),
            min(w, round(scale * (left + width)) + pad),
            min(h, round(scale * (top + height)) + pad),
        )
        host.clip_capsule(generation, clip_box)

    def dispatch(self, request):
        if request.get("op") not in {
            "dashboard.get",
            "approvals.list",
            "activity.list",
            "calls.stop",
        }:
            raise ValueError("Unsupported toolbar operation")
        if request["op"] == "dashboard.get":
            return self._host.dashboard(request)
        return self._host.api.dispatch(request)

    def open_tab(self, tab):
        frame = self._host.frame
        if not frame or not (
            tab in ("setup", "records", "settings", "notes")
            or tab.startswith("approval:")
        ):
            return
        x, y, w, h = frame[0]
        self._host.island.show_console(
            tab="activity" if tab == "records" else tab, anchor=(x, y, x + w, y + h)
        )

    def reset_anchor(self):
        from .desktop_island import DEFAULT_ANCHOR

        self._host.island.anchor = DEFAULT_ANCHOR
        self._host.island.save()

    def move_anchor(self, dx, dy, final):
        from .desktop_island import DEFAULT_ANCHOR

        island = self._host.island
        frame = self._host.frame
        geometry = island.geometry
        if not frame or not geometry:
            return
        if final:
            island.save()
            return
        left, top, right, bottom = island.rect
        _, scale = geometry
        x, y = island.anchor
        if not frame[1] and island.anchor == DEFAULT_ANCHOR:
            y = (frame[0][1] - top) / max(1, bottom - top)
        island.anchor = (
            max(0, min(1, x + dx * scale / max(1, right - left))),
            max(0, min(1, y + dy * scale / max(1, bottom - top))),
        )

    def _client(self):
        island = self._host.island
        client = island.visible_client
        if self._host.frame and client and client == island.checked:
            return client[0]
        return None

    def connector_state(self, name, cid):
        from .desktop_connector import connector_state, has_ticket

        host = self._host
        hwnd = self._client()
        if not hwnd or not host.lock.acquire(False):
            return {"active": False, "available": False}
        try:
            state = connector_state(hwnd, name)
            path = state.get("chatPath") or ""
            host.chat = (
                (host.island.visible_client, path)
                if self._client() == hwnd and CHAT_PATH.fullmatch(path)
                else None
            )
            if cid and CHAT_PATH.fullmatch(path):
                key = (hwnd, cid, path)
                if host.sent != key:
                    host.sent = None
                    token = host.pending.get(cid)
                    if token and has_ticket(hwnd, path, token):
                        self._ticket(cid, path, token)
                        host.pending.pop(cid, None)
                        host.sent = key
                    elif not state["active"]:
                        reply = host.api.dispatch(
                            dict(
                                v=1,
                                op="session.ticket",
                                cid=cid,
                                path=path,
                                lookupOnly=True,
                            )
                        )
                        token = reply.get("data", {}).get("sessionToken")
                        if token and has_ticket(hwnd, path, token):
                            host.sent = key
                state["sent"] = host.sent == key
            else:
                host.sent = None
            return state
        finally:
            host.lock.release()

    def _ticket(self, cid, path, token=None):
        reply = self._host.api.dispatch(
            dict(v=1, op="session.ticket", cid=cid, path=path, draftToken=token)
        )
        if not reply["ok"]:
            raise ValueError(reply["error"]["message"])
        return reply["data"]["sessionToken"]

    def set_connector(self, name, active, cid):
        from .desktop_connector import set_connector, fill_ticket

        host = self._host
        with host.lock:
            hwnd = self._client()
            if not hwnd or type(active) is not bool:
                return {"active": False, "available": False}
            state = set_connector(hwnd, name, active)
            if not active or not state.get("active") or not cid:
                return state
            dash = host.api.dispatch({"v": 1, "op": "dashboard.get"}).get("data", {})
            if not dash.get("capabilities", {}).get("sessionTickets"):
                return state
            path = state.get("chatPath") or ""
            home = HOME.fullmatch(path)
            if not home and not CHAT_PATH.fullmatch(path):
                state["ticketError"] = "Cannot identify the current Gemini chat."
                return state
            key = "draft:" + str(uuid.uuid4()) if home else path

            def get_text():
                token = self._ticket(cid, key)
                if home:
                    host.pending[cid] = token
                return f"会话编号：{token}\n\n"

            try:
                state["ticketFilled"] = fill_ticket(hwnd, name, path, get_text)
            except ValueError as error:
                state["ticketError"] = str(error)
            return state
