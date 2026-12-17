"""Optional Windows backdrop blur. Never sample the screen."""

import ctypes
import sys
import math


class _Accent(ctypes.Structure):
    _fields_ = [(key, ctypes.c_uint32) for key in ("state", "flags", "color", "animation")]


class _Attribute(ctypes.Structure):
    _fields_ = [("attribute", ctypes.c_int), ("data", ctypes.c_void_p), ("size", ctypes.c_size_t)]


def set_blur(hwnd: int, light: bool, enabled: bool = True) -> bool:
    """Ask the compositor for an accent backdrop. False selects the painted fallback."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        import winreg

        user = ctypes.windll.user32
        if enabled:
            if user.GetSystemMetrics(0x1000):  # Remote session
                return False
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            ) as key:
                if not winreg.QueryValueEx(key, "EnableTransparency")[0]:
                    return False
            contrast = (ctypes.c_uint32 * 4)()
            contrast[0] = 8 + ctypes.sizeof(ctypes.c_void_p)
            if user.SystemParametersInfoW(0x42, contrast[0], ctypes.byref(contrast), 0) and contrast[1] & 1:
                return False
        # WCA_ACCENT_POLICY, ACCENT_ENABLE_BLURBEHIND. The visible surface
        # provides the tint so a missing accent cannot turn the card clear.
        policy = _Accent(3 if enabled else 0, 0, 0x20FFFFFF if light else 0x20181818, 0)
        data = _Attribute(19, ctypes.addressof(policy), ctypes.sizeof(policy))
        return bool(user.SetWindowCompositionAttribute(ctypes.c_void_p(hwnd), ctypes.byref(data)))
    except (AttributeError, OSError, ImportError):
        return False


def round_window(hwnd, w, h, radius):
    """Clip the native surface too. Windows owns the region on success."""
    gdi = ctypes.windll.gdi32
    gdi.CreateRoundRectRgn.restype = ctypes.c_void_p
    region = ctypes.c_void_p(gdi.CreateRoundRectRgn(0, 0, w + 1, h + 1, 2 * radius, 2 * radius))
    if not region:
        return False
    if ctypes.windll.user32.SetWindowRgn(ctypes.c_void_p(hwnd), region, 1):
        return True
    gdi.DeleteObject(region)
    return False


class Backdrop:
    """A rounded blur plane behind a layered card, excluding its transparent shadow."""

    def __init__(self):
        self.hwnd = None
        self.layout = None

    def close(self):
        if self.hwnd:
            import win32gui as gui

            if gui.IsWindow(self.hwnd):
                gui.DestroyWindow(self.hwnd)
        self.hwnd = self.layout = None

    def show(self, owner, pos, size, pad, radius, light):
        import win32gui as gui
        import win32con as c

        layout = owner, pos, size, pad, radius, light
        if layout == self.layout:
            return
        self.close()
        if not gui.IsWindow(owner):
            return
        x, y = pos
        w, h = size
        # Some DWM versions paint the accent over the full HWND despite
        # SetWindowRgn. Keep even the rectangle inside the rounded silhouette.
        inset = math.ceil(radius * (1 - math.sqrt(0.5))) + 1
        pad += inset
        radius = max(0, radius - inset)
        w, h = w - 2 * pad, h - 2 * pad
        if min(w, h) <= 0:
            return
        try:
            # NOREDIRECTIONBITMAP lets DWM supply the entire background.
            style = c.WS_EX_TOOLWINDOW | c.WS_EX_TRANSPARENT | c.WS_EX_TOPMOST | 0x08000000 | 0x00200000
            self.hwnd = gui.CreateWindowEx(style, "STATIC", "", c.WS_POPUP, 0, 0, w, h, 0, 0, 0, None)
            if set_blur(self.hwnd, light):
                if round_window(self.hwnd, w, h, radius):
                    gui.SetWindowPos(
                        self.hwnd, owner, x + pad, y + pad, w, h, c.SWP_NOACTIVATE | c.SWP_SHOWWINDOW
                    )
                    self.layout = layout
                    return
        except (OSError, AttributeError, gui.error):
            pass
        self.close()
        self.layout = layout
