"""Animate the app's own WebView2 surface without sampling the desktop."""

import ctypes
import struct
import time

from .desktop_island import paint_layer
from .taskbar import fold


def animations_enabled():
    enabled = ctypes.c_int(1)
    ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
    return bool(enabled.value)


def opacity(window, value):
    import win32con as c
    import win32gui as gui

    # WinForms.Opacity rebuilds the extended style and restores WS_EX_APPWINDOW.
    hwnd = window.native.Handle.ToInt64()
    style = gui.GetWindowLong(hwnd, c.GWL_EXSTYLE)
    desired = (style | c.WS_EX_TOOLWINDOW | c.WS_EX_LAYERED) & ~c.WS_EX_APPWINDOW
    if style != desired:
        gui.SetWindowLong(hwnd, c.GWL_EXSTYLE, desired)
    gui.SetLayeredWindowAttributes(hwnd, 0, round(255 * value), c.LWA_ALPHA)


def capture(window):
    from PIL import Image, ImageDraw
    import win32gui as gui

    hwnd = window.native.Handle.ToInt64()
    _, _, w, h = gui.GetClientRect(hwnd)
    header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, w * h * 4, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    create = ctypes.windll.gdi32.CreateDIBSection
    create.restype = ctypes.c_void_p
    bmp = create(None, header, 0, ctypes.byref(bits), None, 0)
    if not bmp:
        raise ctypes.WinError()
    dc = gui.CreateCompatibleDC(0)
    old = gui.SelectObject(dc, bmp)
    try:
        if not ctypes.windll.user32.PrintWindow(hwnd, dc, 3):
            raise ctypes.WinError()
        image = Image.frombytes("RGB", (w, h), ctypes.string_at(bits, w * h * 4), "raw", "BGRX")
        if all(lo == hi for lo, hi in image.getextrema()):
            return None
        dpi = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(hwnd)) or 96
        mask = Image.new("L", (w, h))
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), round(8 * dpi / 96), fill=255)
        image.putalpha(mask)
        return image.convert("RGBa")
    finally:
        gui.SelectObject(dc, old)
        gui.DeleteObject(bmp)
        gui.DeleteDC(dc)


def expand(small, large, target, t):
    """Scale the current silhouette, then crossfade its contents in the same bounds."""
    from PIL import Image

    source, origin = small
    if t <= 0:
        return small
    if t >= 1:
        return large, target
    p = 1 - (1 - t) ** 3 * (1 + 2 * t)

    def interpolate(a, b):
        return round(a + (b - a) * p)

    pos = tuple(map(interpolate, origin, target))
    size = tuple(map(interpolate, source.size, large.size))
    mix = min(1, max(0, (t - 0.10) / 0.55))
    dest = large.resize(size, Image.Resampling.NEAREST)
    if mix < 1:
        start = source.resize(size, Image.Resampling.NEAREST)
        dest = Image.blend(start, dest, mix * mix * (3 - 2 * mix))
    return dest, pos


def capture_ready(window, opening):
    """WebView2 can report loaded before its first nonempty compositor frame."""
    deadline = time.perf_counter() + (0.45 if opening else 0.05)
    if opening:
        time.sleep(0.06)
    while True:
        try:
            card = capture(window)
        except OSError:
            card = None
        if card is not None or time.perf_counter() >= deadline:
            return card
        time.sleep(0.024)


def animate(window, anchor, taskbar, opening, origin=None, source=None, card=None, on_reveal=None):
    import win32gui as gui
    import win32con as c

    form = window.native.Handle.ToInt64()
    if card is not None:
        # A cached frame skips the blocking PrintWindow capture on open. Only
        # trust it while it still matches the window's client size.
        try:
            size = gui.GetClientRect(form)[2:]
        except Exception:
            size = None
        if size != card.size:
            card = None
    if card is None:
        card = capture_ready(window, opening)
    if card is None:
        if opening and on_reveal is not None:
            try:
                on_reveal()
            except Exception:
                opacity(window, 1.0)
        return

    def reveal(frame, at):
        # Prepare the window's final look (backdrop, translucent alpha) while
        # the overlay still covers it, then dissolve the overlay into the real
        # window over real time (independent of monitor refresh rate) with
        # zero-slope easing at both ends, so the hand-off never reads as a pop.
        value = 1.0
        if on_reveal is not None:
            try:
                result = on_reveal()
                if isinstance(result, (int, float)):
                    value = float(result)
            except Exception:
                value = 1.0
        opacity(window, value)
        ctypes.windll.dwmapi.DwmFlush()
        if on_reveal is not None:
            started = time.perf_counter()
            settle = 0.18
            while True:
                t = min(1.0, (time.perf_counter() - started) / settle)
                ease = t * t * (3 - 2 * t)
                alpha = 1.0 - ease
                if alpha > 0.008:
                    paint_layer(layer, frame.point(lambda v: round(v * alpha)), at)
                    ctypes.windll.dwmapi.DwmFlush()
                if t >= 1.0:
                    break
            opacity(window, value)
            ctypes.windll.dwmapi.DwmFlush()

    target = gui.GetWindowRect(form)[:2]
    left, top, right, bottom = anchor
    center = ((left + right) / 2, (top + bottom) / 2)
    small = taskbar.handoff if opening else None
    if source:
        small = source.frame, source.pos
    elif small:
        small = small[0].convert("RGBa"), small[1]
    layer = gui.CreateWindowEx(
        c.WS_EX_LAYERED | c.WS_EX_TOOLWINDOW | c.WS_EX_TOPMOST | c.WS_EX_TRANSPARENT | 0x08000000,
        "STATIC",
        "",
        c.WS_POPUP,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        None,
    )
    try:
        duration = 0.28 if small else 0.24 if opening else 0.18
        start = time.perf_counter()
        first = True
        while True:
            t = 0 if first else min(1, (time.perf_counter() - start) / duration)
            if small:
                image, pos = expand(small, card, target, t if opening else 1 - t)
                if not opening and t > 0.7:
                    # Fade the returned snapshot without reviving the dismissed request.
                    image = image.point(lambda value: value * ((1 - t) / 0.3))
            else:
                point = origin() if origin else taskbar.dot_center
                image, pos = fold(card, target, point or center, t if opening else 1 - t)
            paint_layer(layer, image, pos)
            if first:
                gui.ShowWindow(layer, c.SW_SHOWNOACTIVATE)
                if source:
                    source.ready.set()
                elif small:
                    ctypes.windll.user32.ShowWindowAsync(ctypes.c_void_p(taskbar.peek.hwnd), c.SW_HIDE)
                    taskbar.handoff = None
                if not opening:
                    window.hide()
                first = False
            if t >= 1:
                break
            ctypes.windll.dwmapi.DwmFlush()
        if opening:
            reveal(image, pos)
    finally:
        gui.DestroyWindow(layer)
