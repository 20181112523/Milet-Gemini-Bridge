"""A separate, non-activating layered window. No hooks inside Gemini."""

import ctypes
import logging
import os
import struct
import threading
import time
from functools import lru_cache
from pathlib import Path

from .chat_bar import DOT_X, chat_width, render_chat_bar
from .island_motion import motion
from .island_view import (
    HEADER,
    PAD,
    PILL,
    WIDE,
    bar_origin,
    render_bar,
    placement,
)
from .settings import read_json, write_json

log = logging.getLogger(__name__)
DEFAULT_ANCHOR = (0.5, 0.055)

# Only cache the compact bar's quantized silhouettes. Hover transitions
# and the approval highlight have continuously changing frame keys.
compact_bar = lru_cache(maxsize=96)(render_bar)


def cursor_pos(gui=None):
    """Return the cursor position, or None when the desktop denies access (e.g. RDP/UAC)."""
    if gui is None:
        import win32gui as gui
    error = getattr(gui, "error", None)
    errors = (
        (error, OSError)
        if isinstance(error, type) and issubclass(error, BaseException)
        else (OSError,)
    )
    try:
        return gui.GetCursorPos()
    except errors:
        return None


def approach(value, goal, elapsed, duration):
    # Reversible, time-based motion; no jumps if the pointer changes direction.
    step = elapsed / duration
    return min(goal, value + step) if goal > value else max(goal, value - step)


class LiquidMotion:
    """Spring the silhouette only. The anchor never overshoots the chat center."""

    def __init__(self):
        self.center = None
        self.direction = 1
        self.stretch = self.speed = 0.0
        self.inset = self.start = self.goal = 0.0
        self.progress = 1.0

    def slide(self, goal, elapsed, animate):
        if not animate:
            self.progress = 1.0
            self.inset = self.goal = goal
        elif goal != self.goal:
            self.start, self.goal, self.progress = self.inset, goal, 0.0
        if self.progress < 1:
            t = self.progress = min(1, self.progress + elapsed / 0.29)
            self.inset = motion("slideFrame", self.start, goal, t * 0.29)
        return self.inset

    def step(self, center, elapsed, animate):
        dx = center - self.center if self.center is not None else 0
        self.center = center
        if not animate or abs(dx) > 240 or not (dx or self.stretch or self.speed):
            self.stretch = self.speed = 0.0
            return 0, 1
        if dx:
            self.direction = 1 if dx > 0 else -1
        self.stretch, self.speed, amount = motion("liquidFrame", self.stretch, self.speed, dx, elapsed)
        return amount, self.direction if amount > 0 else 1


class Shuttle:
    """Interpolate between the home anchor and the measured composer dock."""

    def __init__(self):
        self.y = self.v = self.width = self.vw = 0.0
        self.active = False

    def step(self, dock, dt, animate):
        goal = float(dock)
        if not self.active and self.y == goal:
            return goal
        if animate:
            self.y, self.v = motion("flightAxis", self.y, self.v, goal, dt, not dock)
            self.width, self.vw = motion("flightAxis", self.width, self.vw, goal, dt, not dock, True)
        self.active = (
            animate
            and max(abs(self.y - goal), abs(self.width - goal), abs(self.v) / 10, abs(self.vw) / 10) > 0.0005
        )
        if not self.active:
            self.y = self.width = goal
            self.v = self.vw = 0.0
        return self.y


class MinimizeFlight:
    """Keep the last painted frame, even if the foreground HWND already changed."""

    duration = 0.40

    def __init__(self, client, image, position, now):
        self.client = client
        self.image = image
        self.position = position
        self.lost_focus = now
        self.started = None

    def frame(self, dot, now):
        from PIL import Image

        t = min(1, (now - self.started) / self.duration)
        if not t:
            return self.image, self.position
        p = t * t * (3 - 2 * t)
        # Lead horizontally and let the vertical axis catch up as the pill
        # narrows. Both axes land at the current dot, including on a top bar.
        bend = 0.34 * p * (1 - p)
        x, y = self.position
        w, h = self.image.size
        width = max(1, round(w * (1 - p - bend)))
        height = max(1, round(h * (1 - p + bend)))
        cx = x + (w - 1) / 2
        cy = y + (h - 1) / 2
        left = round(cx + (dot[0] - cx) * (p + bend) - (width - 1) / 2)
        top = round(cy + (dot[1] - cy) * (p - bend) - (height - 1) / 2)
        return self.image.resize((width, height), Image.Resampling.BILINEAR), (left, top)


def composer_dock(height, gap, field_height, scale):
    # No DOM padding is available in the native app. Leave the editor clear.
    below = gap >= (HEADER + 10) * scale
    y = height - gap + 5 * scale if below else height - gap - field_height - (HEADER + 8) * scale
    return (y, below) if y >= 44 * scale else None


def sidebar_inset(chat, nav, body, scale):
    # An overlay drawer doesn't displace the chat. Keep the original anchor
    # for that layout and for the narrow collapsed icon rail.
    inset = body.Left - chat.Left
    if inset <= 100 * scale:
        return 0
    # UIA reads are not atomic. Different layout frames must not be
    # interpreted as a collapsed sidebar.
    if (
        body.Width < 180 * scale
        or abs(body.Right - chat.Right) > 2 * scale
        or abs(nav.Right - body.Left) > 2 * scale
        or body.Height < chat.Height * 0.8
    ):
        return None
    return nav.Width


def paint_layer(hwnd, image, position):
    import win32gui as gui

    w, h = image.size
    pixels = image.convert("RGBa").tobytes("raw", "BGRa")
    # A device-dependent bitmap can lose the alpha channel during conversion.
    # Write premultiplied pixels directly to a top-down 32-bit DIB instead.
    header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    create = ctypes.windll.gdi32.CreateDIBSection
    create.restype = ctypes.c_void_p
    bmp = create(None, header, 0, ctypes.byref(bits), None, 0)
    if not bmp:
        raise ctypes.WinError()
    ctypes.memmove(bits, pixels, len(pixels))
    dc = gui.CreateCompatibleDC(0)
    old = gui.SelectObject(dc, bmp)
    try:
        gui.UpdateLayeredWindow(hwnd, 0, position, (w, h), dc, (0, 0), 0, (0, 0, 255, 1), 2)
    finally:
        gui.SelectObject(dc, old)
        gui.DeleteObject(bmp)
        gui.DeleteDC(dc)


def load_automation():
    import clr
    from System.Runtime.InteropServices import RuntimeEnvironment

    for name in ("WindowsBase", "UIAutomationTypes", "UIAutomationClient"):
        clr.AddReference(str(Path(RuntimeEnvironment.GetRuntimeDirectory()) / "WPF" / (name + ".dll")))


def chat_reader():
    load_automation()
    from System import IntPtr
    from System.Windows.Automation import (
        AutomationElement,
        ControlType,
        PropertyCondition,
        TreeScope,
        TreeWalker,
    )

    condition = PropertyCondition(AutomationElement.ClassNameProperty, "chat-app")
    edit = PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit)
    walker = TreeWalker.RawViewWalker
    chat = previous = field = None

    def composer():
        nonlocal field
        if field is None:
            node = chat.FindFirst(TreeScope.Descendants, edit)
            for _ in range(10):
                if node is None or node.Current.ClassName == "chat-app":
                    return None
                if "input-area" in node.Current.ClassName.split():
                    field = node
                    break
                node = walker.GetParent(node)
        if field is None:
            return None
        bounds = field.Current.BoundingRectangle
        if bounds.IsEmpty or bounds.Width <= 0 or field.Current.IsOffscreen:
            field = None
            return None
        if "is-zero-state" in field.Current.ClassName.split():
            return ()
        gap = chat.Current.BoundingRectangle.Bottom - bounds.Bottom
        return (gap, bounds.Height, bounds.Width) if gap >= 0 else None

    def read(key):
        nonlocal chat, previous, field
        read.composer = None
        hwnd, _, scale = key
        if previous != key or chat is None:
            field = None
            root = AutomationElement.FromHandle(IntPtr(hwnd))
            chat = root.FindFirst(TreeScope.Descendants, condition)
            previous = key
        if chat is None:
            return None
        try:
            read.composer = composer()
        except Exception:
            field = None
        try:
            node = walker.GetFirstChild(chat)
            # A menu button sometimes precedes the sidebar.
            for _ in range(3):
                if node is None:
                    break
                classes = node.Current.ClassName.split()
                if "ng-animating" in classes:
                    return None
                if "sidenav-open" in classes:
                    body = walker.GetNextSibling(node)
                    return sidebar_inset(
                        chat.Current.BoundingRectangle,
                        node.Current.BoundingRectangle,
                        body.Current.BoundingRectangle,
                        scale,
                    )
                if "collapsed" in classes:
                    return 0
                node = walker.GetNextSibling(node)
            chat = None
            return None
        except Exception:
            chat = None
            raise

    return read


def desktop_theme():
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        ) as key:
            return bool(winreg.QueryValueEx(key, "AppsUseLightTheme")[0])
    except OSError:
        return False


class DesktopIsland:
    def __init__(self, directory, show_console, *, demo=False):
        self.path = directory / "island.json"
        self.demo = demo
        self.show_console = show_console
        self.toolbar = None
        self.minimize_candidate = None
        self.drawer_handle = lambda: None
        self.taskbar_dot = lambda: None
        self.visible_client = self.departure = None
        self.checked = None
        self.gemini_client = None
        self.dot_center = None
        self.anchor = DEFAULT_ANCHOR
        self.enabled = bool(demo)
        self.native_island = False
        if not demo:
            try:
                prefs = read_json(self.path, {})
                x, y = prefs.get("anchor", self.anchor)
                if 0 <= x <= 1 and 0 <= y <= 1:
                    self.anchor = (x, y)
                self.enabled = prefs.get("enabled", False) is True
                self.native_island = prefs.get("nativeIsland", False) is True
            except (ValueError, TypeError, AttributeError, OSError):
                log.warning("Cannot read island preferences")
        self.stopped = threading.Event()
        self.ready = False
        self.state = (False, True, None, 0, True)
        self.last_id = None
        self.hover = self.down = self.drag = None
        self.geometry = self.frame = None
        self.image = None
        self.bar_width = 0
        self.hits = {}
        self.reveal = 0.0
        self.last_tick = self.hover_until = self.theme_check = 0.0
        self.light = self.animating = self.orbiting = False
        self.motion = True
        self.layout_target = self.window_rect = None
        self.layout_since = 0.0
        self.sidebar = (None, 0)
        self.open_sidebar = None
        self.pending_sidebar = None
        self.liquid = LiquidMotion()
        self.shuttle = Shuttle()
        self.composer = (None, (), 0)
        self.chat_info = ("", "")
        self.dock_width = 0
        self.bar_key = None
        self.thread = threading.Thread(target=self.run, name="DesktopIsland", daemon=True)

    def save(self):
        if not self.demo:
            try:
                prefs = {"enabled": self.enabled, "anchor": self.anchor}
                if self.native_island:
                    prefs["nativeIsland"] = True
                write_json(self.path, prefs)
            except OSError:
                log.warning("Cannot save island preferences")

    def toggle(self):
        self.enabled = not self.enabled
        self.save()

    def stop(self):
        self.stopped.set()

    def update(self, online, lang, item=None, count=0, connected=True):
        self.state = (online, lang == "zh-CN", item, count, bool(connected))

    def action(self, key):
        online, _, _, count, connected = self.state
        needs_pair = online and not connected and not count and not self.demo
        if key == "toggle" and (needs_pair or not online):
            tab = "setup"
        else:
            tab = "settings" if key in ("toggle", "permissions") else key
        if tab not in ("activity", "notes", "settings", "setup") or self.demo or not self.geometry:
            return
        (x, y), scale = self.geometry
        pad = round(PAD * scale)
        # This window never authorizes a request. Both launchers open the
        # same in-process web drawer with the current queue and policy.
        anchor = (x + pad, y + pad, x + self.image.width - pad, y + self.image.height - pad)
        self.show_console(tab=tab, anchor=anchor)

    def target(self):
        import win32gui as gui
        import win32api
        import win32process

        hwnd = gui.GetForegroundWindow()
        if hwnd and self.checked and self.matches:
            toolbar = getattr(self, "toolbar", None)
            own = {
                self.drawer_handle(),
                getattr(toolbar, "hwnd", None),
                getattr(toolbar, "webview_hwnd", None),
            }
            own.discard(None)
            if hwnd in own:
                # An open popover briefly takes the foreground so its search
                # field can receive the keyboard; keep treating the window
                # underneath as the active client instead of hiding.
                hwnd = self.checked[0]
        if not hwnd or gui.IsIconic(hwnd) or not gui.IsWindowVisible(hwnd):
            return None
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        if (hwnd, pid) != self.checked:
            self.checked = (hwnd, pid)
            self.matches = False
            if gui.GetClassName(hwnd) == "Chrome_WidgetWin_1":
                proc = win32api.OpenProcess(0x1000, False, pid)
                try:
                    path = ctypes.create_unicode_buffer(32768)
                    length = ctypes.c_ulong(len(path))
                    ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(
                        ctypes.c_void_p(int(proc)), 0, path, ctypes.byref(length)
                    )
                    self.matches = bool(ok and Path(path.value).name.lower() == "gemini.exe")
                finally:
                    proc.Close()
            if self.matches:
                self.gemini_client = self.checked
        if not self.matches:
            return None
        left, top = gui.ClientToScreen(hwnd, (0, 0))
        _, _, w, h = gui.GetClientRect(hwnd)
        scale = (ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(hwnd)) or 96) / 96
        return (left, top, left + w, top + h), scale

    def hit(self, point):
        if point is None or not self.geometry or self.image is None or not getattr(self, "bar_width", 0):
            return None
        (x, y), _ = self.geometry
        u = (point[0] - x) * (self.bar_width + 2 * PAD) / self.image.width - PAD
        v = (point[1] - y) * (HEADER + 2 * PAD) / self.image.height - PAD
        for key, (left, top, right, bottom) in self.hits.items():
            if left <= u < right and top <= v < bottom:
                if key == "toggle" and not self.demo and right >= WIDE - 1 and u >= right - 34:
                    return "permissions"
                return key
        return None

    def message(self, hwnd, msg, wp, lp):
        import win32gui as gui
        import win32con as c

        if msg == c.WM_MOUSEACTIVATE:
            return 3  # MA_NOACTIVATE
        if msg == c.WM_NCHITTEST:
            if not self.geometry:
                return c.HTTRANSPARENT
            mx, my = ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short(lp >> 16).value
            return c.HTCLIENT if self.hit((mx, my)) else c.HTTRANSPARENT
        if msg == c.WM_CAPTURECHANGED:
            self.down = self.drag = None
            return 0
        if msg == c.WM_RBUTTONUP:
            if self.demo:
                self.stop()
            else:
                self.anchor = DEFAULT_ANCHOR
                self.save()
            return 0
        if msg not in (c.WM_LBUTTONDOWN, c.WM_LBUTTONUP, c.WM_MOUSEMOVE):
            return gui.DefWindowProc(hwnd, msg, wp, lp)
        point = cursor_pos(gui)
        if point is None and self.geometry:
            (gx, gy), _ = self.geometry
            point = (
                gx + ctypes.c_short(lp & 0xFFFF).value,
                gy + ctypes.c_short(lp >> 16).value,
            )
        key = self.hit(point)
        if msg == c.WM_LBUTTONDOWN:
            if point is not None:
                self.down = (key, self.last_id, point, self.anchor)
                gui.SetCapture(hwnd)
        elif msg == c.WM_MOUSEMOVE and self.down and self.down[0] == "toggle" and wp & c.MK_LBUTTON:
            if point is not None:
                _, _, (x, y), (ax, ay) = self.down
                dx, dy = point[0] - x, point[1] - y
                if self.drag or abs(dx) + abs(dy) > 5:
                    left, top, right, bottom = self.rect
                    self.drag = True
                    self.anchor = (
                        max(0, min(1, ax + dx / max(1, right - left))),
                        max(0, min(1, ay + dy / max(1, bottom - top))),
                    )
        elif msg == c.WM_LBUTTONUP and self.down:
            pressed, identity, _, _ = self.down
            dragged = self.drag
            self.down = None
            if gui.GetCapture() == hwnd:
                gui.ReleaseCapture()
            if dragged:
                self.drag = None
                self.save()
            elif pressed and key == pressed and identity == self.last_id:
                self.action(key)
        return 0

    def accept_sidebar(self, key, started, width):
        if key != self.layout_target or started < self.layout_since:
            return
        if width is None or self.sidebar == (key, width):
            self.pending_sidebar = None
            return
        # UIA can repeat a partially expanded width for several polls. Only
        # the confirmed endpoint for this window and DPI can bypass settling.
        if width and self.open_sidebar != (key, width):
            pending = self.pending_sidebar
            if not pending or pending[:2] != (key, width) or pending[2] < self.layout_since:
                self.pending_sidebar = key, width, started
                return
            if started - pending[2] < 0.30:
                return
            self.open_sidebar = key, width
        self.pending_sidebar = None
        self.sidebar = key, width

    def track_sidebar(self):
        # Cross-process UI Automation calls can stall. Keep them off the
        # window message loop, and only query the foreground Gemini client.
        ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        read = None
        while not self.stopped.wait(0.025 if self.pending_sidebar else 0.10):
            key = self.layout_target
            started = time.monotonic()
            if key is None or started - self.layout_since < 0.12:
                self.pending_sidebar = None
                continue
            if read is None:
                try:
                    read = chat_reader()
                except Exception:
                    log.warning("Sidebar tracking unavailable", exc_info=True)
                    return
            try:
                width = read(key)
                if read.composer is not None and key == self.layout_target and started >= self.layout_since:
                    self.composer = key, read.composer, started
                self.accept_sidebar(key, started, width)
            except Exception:
                # Navigation can invalidate the cached accessibility element.
                self.pending_sidebar = None
                self.stopped.wait(0.35)

    def minimize_tick(self, now):
        import win32con as c
        import win32gui as gui
        import win32process
        import pywintypes

        flight = self.departure
        dot = self.taskbar_dot()
        if not self.motion or not self.enabled or dot is None:
            return False
        if flight.started is None and now - flight.lost_focus >= 0.15:
            return False
        hwnd, pid = flight.client
        try:
            if not gui.IsWindowVisible(hwnd) or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
                return False
            if not gui.IsIconic(hwnd):
                # The shell may take focus just before setting WS_MINIMIZE.
                # Hide immediately on a normal switch while awaiting confirmation.
                if flight.started is None:
                    if gui.IsWindowVisible(self.hwnd):
                        gui.ShowWindow(self.hwnd, c.SW_HIDE)
                    return True
                return False
        except pywintypes.error:
            return False  # The client exited between the two checks.
        if flight.started is None:
            flight.started = now
            gui.ShowWindow(self.hwnd, c.SW_SHOWNOACTIVATE)
        image, position = flight.frame(dot, now)
        paint_layer(self.hwnd, image, position)
        return now - flight.started < flight.duration

    def refresh(self, target):
        import win32gui as gui
        import win32con as c

        host_toolbar = self.toolbar if self.toolbar and not getattr(self.toolbar, "failed", False) else None
        toolbar = (
            host_toolbar
            if host_toolbar is not None and getattr(host_toolbar, "ready", False)
            else None
        )
        if not target:
            if toolbar:
                client = self.visible_client
                if client and self.enabled and self.motion and self.toolbar.scene:
                    self.minimize_candidate = client, time.monotonic()
                minimized = False
                if self.minimize_candidate:
                    import win32process
                    import pywintypes
                    (hwnd, pid), since = self.minimize_candidate
                    try:
                        same = gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                        minimized = same and gui.IsIconic(hwnd)
                        if same and not minimized and time.monotonic() - since < 0.15:
                            # The shell can take focus just before it minimizes
                            # Gemini. Leave the client association empty meanwhile.
                            self.visible_client = None
                            self.animating = True
                            return
                    except pywintypes.error:
                        pass
                    self.minimize_candidate = None
                self.toolbar.hide(minimized)
                self.visible_client = self.geometry = None
                self.animating = bool(self.toolbar.departure_end)
                return
            if self.geometry:
                if self.visible_client and self.image is not None and self.motion and self.enabled and self.taskbar_dot() is not None:
                    self.departure = MinimizeFlight(
                        self.visible_client, self.image, self.geometry[0], time.monotonic()
                    )
                else:
                    gui.ShowWindow(self.hwnd, c.SW_HIDE)
                self.visible_client = None
                self.geometry = self.down = self.drag = None
                self.last_tick = self.hover_until = 0.0
                self.reveal = 0.0
                self.animating = self.orbiting = False
                if gui.GetCapture() == self.hwnd:
                    gui.ReleaseCapture()
            if self.departure:
                self.animating = self.minimize_tick(time.monotonic())
                if not self.animating:
                    self.departure = None
                    gui.ShowWindow(self.hwnd, c.SW_HIDE)
            return
        self.departure = None
        rect, scale = target
        if host_toolbar is not None and toolbar is None:
            # 唤醒主线程去创建 WebView2 工具栏；在其就绪前先由本机灵动岛绘制。
            host_toolbar.follow(rect, scale, None, 0, self.motion)
        online, zh, item, count, connected = self.state
        needs_pair = online and not connected and not count and not self.demo
        identity = item and item["id"]
        now = time.monotonic()
        if rect != self.window_rect:
            self.layout_since = now
            self.window_rect = rect
        if now >= self.theme_check:
            self.light = desktop_theme()
            enabled = ctypes.c_int(1)
            ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
            self.motion = bool(enabled.value)
            self.theme_check = now + 3
        if toolbar:
            # Send endpoints only. WebView2 owns all intermediate frames,
            # including the compact/expanded state and the flight silhouette.
            self.minimize_candidate = None
            if gui.IsWindowVisible(self.hwnd):
                gui.ShowWindow(self.hwnd, c.SW_HIDE)
                self.geometry = None
                self.frame = self.bar_key = None
            left, top, right, bottom = rect
            key, inset = self.sidebar
            if key == self.layout_target and inset < right - left - 160 * scale:
                left += round(inset)
            self.rect = left, top, right, bottom
            field_key, field, sampled = self.composer
            dock = None
            if (field and field_key == self.layout_target and now - sampled < 2
                    and self.anchor == DEFAULT_ANCHOR):
                dock = composer_dock(bottom-top, field[0], field[1], scale)
            self.geometry = (left, top), scale
            self.visible_client = self.checked
            self.animating = False
            self.toolbar.follow(rect, scale, dock, field[2] if dock else 0, self.motion)
            return
        # Standalone preview without WebView2.
        if self.last_id != identity:
            self.last_id = identity
            self.down = None
        self.hover = self.hit(cursor_pos(gui))
        if self.hover in ("toggle", "permissions"):
            self.hover_until = now + 0.24
        elapsed = (
            min(0.08, now - self.last_tick)
            if self.last_tick and self.motion
            else (1 / 60 if self.motion else 1)
        )
        self.last_tick = now
        left, top, right, bottom = self.window_rect
        key, width = self.sidebar
        goal = width if key == self.layout_target and width < right - left - 160 * scale else 0
        animate = self.motion and bool(self.geometry) and self.geometry[1] == scale
        # Idle polling time precedes the slide and isn't part of its first frame.
        inset = self.liquid.slide(goal, 0 if goal != self.liquid.goal else elapsed, animate)
        self.rect = left + round(inset), top, right, bottom
        left = self.rect[0]
        field_key, field, sampled = self.composer
        height = bottom - top
        dock = None
        if (
            field
            and field_key == self.layout_target
            and now - sampled < 2
            and self.anchor == DEFAULT_ANCHOR
            and not self.drag
        ):
            dock = composer_dock(height, field[0], field[1], scale)
        if dock:
            self.dock_y, self.below = dock
            self.dock_width = field[2]
        home_y = height * self.anchor[1]
        travel = getattr(self, "dock_y", home_y) - home_y
        progress = self.shuttle.step(bool(dock), elapsed, animate and not self.drag)
        y = home_y + travel * progress
        if dock:
            y = min(y, self.dock_y + (min(6 * scale, field[0] - (HEADER + 5) * scale) if self.below else 0))
        else:
            y = max(home_y - 10 * scale, y)
        wide = float(
            bool(count or needs_pair or now < self.hover_until or self.drawer_handle()) and right - left >= WIDE * scale
        )
        self.reveal = approach(self.reveal, wide, elapsed, 0.34 if wide else 0.30)
        center = (left + (right - left) * self.anchor[0]) / scale
        reveal = 1 - (1 - self.reveal) ** 3
        expansion = min(1, max(0, self.shuttle.width))
        stretch, direction = self.liquid.step(center, elapsed, animate)
        if (right - left) / scale < PILL + (WIDE - PILL) * reveal + 38:
            stretch = 0
        self.animating = (
            self.reveal != wide
            or self.liquid.progress < 1
            or self.shuttle.active
            or bool(self.liquid.stretch or self.liquid.speed)
        )
        self.orbiting = bool(count and self.motion)
        phase = round((now % 5.6) / 5.6, 3) if self.orbiting else 0 if count else None
        high = bool(
            item
            and (
                item.get("risk") == "high"
                or item["action"]
                in {"delete_file", "git_exec", "shutdown_pc", "suspend_pc", "window_screenshot"}
            )
        )
        if expansion:
            full = chat_width(right - left, self.dock_width, scale)
            width = round(PILL + (full - PILL) * expansion)
            bar_key = (
                width,
                scale,
                online,
                zh,
                count,
                self.light,
                self.chat_info,
                self.hover,
                phase,
                high,
                min(0.66, expansion),
            )
        else:
            bar_key = (
                scale,
                reveal,
                online,
                zh,
                self.demo,
                count,
                self.light,
                phase,
                high,
                stretch,
                direction,
                needs_pair,
            )
        if bar_key != self.bar_key:
            if expansion:
                self.bar, self.hits = render_chat_bar(*bar_key)
                self.bar_width = width
            else:
                draw = compact_bar if not reveal and phase is None else render_bar
                self.bar = draw(*bar_key)
                self.bar_width = self.bar.width / scale - 2 * PAD
                self.hits = {"toggle": (0, 0, self.bar_width, HEADER)}
            self.bar_key = bar_key
        sx, sy = (1, 1)
        if self.shuttle.active:
            over = max(0, y - self.dock_y if dock else home_y - y)
            sx, sy = motion("flightScale", self.shuttle.v * travel / scale, over / scale)
        frame = (bar_key, sx, sy)
        changed = frame != self.frame
        if changed:
            bar = self.bar
            if (sx, sy) != (1, 1):
                bar = bar.resize((round(bar.width * sx), round(bar.height * sy)))
            self.image = bar
            self.frame = frame
        position = placement(self.rect, self.image.size, scale, (self.anchor[0], y / max(height, 1)))
        if position is None:
            return self.refresh(None)
        if changed or not self.geometry:
            paint_layer(self.hwnd, self.image, position)
        # Foreground transitions can demote a newly shown popup without moving it.
        if (
            self.geometry != (position, scale)
            or not gui.GetWindowLong(self.hwnd, c.GWL_EXSTYLE) & c.WS_EX_TOPMOST
        ):
            gui.SetWindowPos(
                self.hwnd, c.HWND_TOPMOST, *position, 0, 0, c.SWP_NOACTIVATE | c.SWP_NOSIZE | c.SWP_SHOWWINDOW
            )
            self.geometry = position, scale
        if expansion:
            self.dot_center = (
                position[0] + round(self.image.width * (PAD + DOT_X) / (self.bar_width + 2 * PAD)),
                position[1] + round(self.image.height / 2),
            )
        else:
            self.dot_center = bar_origin(position, self.image.size, reveal, stretch, direction)
        self.visible_client = self.checked

    def run(self):
        import win32gui as gui
        import win32con as c
        import win32api
        import pywintypes

        user = ctypes.windll.user32
        user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        cls = gui.WNDCLASS()
        cls.lpszClassName = f"GeminiBridgeIsland{os.getpid()}"
        cls.hInstance = win32api.GetModuleHandle(None)
        cls.lpfnWndProc = self.message
        cls.hCursor = gui.LoadCursor(0, c.IDC_ARROW)
        gui.RegisterClass(cls)
        self.hwnd = gui.CreateWindowEx(
            c.WS_EX_LAYERED | c.WS_EX_TOOLWINDOW | c.WS_EX_TOPMOST | 0x08000000,
            cls.lpszClassName,
            "Bridge Island Preview" if self.demo else "Bridge Island",
            c.WS_POPUP,
            0,
            0,
            0,
            0,
            0,
            0,
            cls.hInstance,
            None,
        )
        threading.Thread(target=self.track_sidebar, name="GeminiLayout", daemon=True).start()
        try:
            while not self.stopped.is_set() and not gui.PumpWaitingMessages():
                try:
                    target = self.target() if self.enabled else None
                except pywintypes.error:
                    target = None
                self.layout_target = (*self.checked, target[1]) if target else None
                self.refresh(target)
                self.ready = True
                # Keep the fast cadence between successive resize events too.
                moving = target and time.monotonic() - self.layout_since < 0.12
                active = moving or self.animating or self.drag
                # DwmFlush waits for the next compositor frame, including the
                # time already spent painting. Keep idle windows off vsync.
                if active and ctypes.windll.dwmapi.DwmFlush() == 0:
                    continue
                wait_ms = 5 if active else 32 if target else 90
                # Wake immediately for pointer input instead of waiting for the next frame.
                user.MsgWaitForMultipleObjects(0, None, False, wait_ms, c.QS_ALLINPUT)
        except Exception:
            log.exception("Desktop island failed")
        finally:
            self.stopped.set()
            self.ready = False
            gui.DestroyWindow(self.hwnd)
            gui.UnregisterClass(cls.lpszClassName, cls.hInstance)


if __name__ == "__main__":
    # Local, interactive preview. No connection to the approval database or server.
    if os.name != "nt":
        raise SystemExit("This preview requires Windows.")
    preview = DesktopIsland(Path("."), None, demo=True)
    preview.update(True, "zh-CN")
    preview.run()
