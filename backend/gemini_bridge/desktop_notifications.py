"""Non-activating Windows notifications. The drawer owns all authorization."""

import ctypes
from dataclasses import dataclass, field
import math
import os
import time
import threading
import unicodedata

from .desktop_island import paint_layer
from .native_glass import Backdrop
from .island_view import DARK, LIGHT, PAD, K, _font, box, shell, text

WIDTH, HEIGHT = 348, 124


@dataclass(frozen=True)
class Notice:
    kind: str
    ids: frozenset[str] = field(repr=False)
    title: str
    description: str
    action: str
    tab: str = field(repr=False)


def _label(value):
    clean = "".join(" " if unicodedata.category(c).startswith("C") else c for c in str(value or ""))
    return " ".join(clean.split())


def requests(links, approvals, item, activity, zh, names=None, sessions=None, url_change=None, recovered=None,
             suggest_tailscale=False):
    result = []
    if suggest_tailscale:
        result.append(Notice(
            "url", frozenset(("cloudflare-unavailable",)),
            "Cloudflare 隧道暂不可用" if zh else "Cloudflare tunnel unavailable",
            "本地服务正常，可改用 Tailscale Funnel。" if zh else "Local service is running. You can use Tailscale Funnel.",
            "查看连接选项" if zh else "View connection options",
            "service",
        ))
    elif url_change:
        result.append(Notice(
            "url", frozenset((url_change,)),
            "MCP 网址已更换" if zh else "MCP URL changed",
            "新网址已可用，请在 Gemini 中更新。" if zh else "Update the server URL in Gemini.",
            "查看并复制新网址" if zh else "View and copy new URL",
            "setup",
        ))
    elif recovered:
        result.append(Notice(
            "url", frozenset((recovered,)),
            "公网隧道已恢复" if zh else "Tunnel restored",
            "现在可以连接 Gemini。" if zh else "You can now connect Gemini.",
            "查看并复制网址" if zh else "View and copy URL",
            "setup",
        ))
    if links:
        result.append(
            Notice(
                "pair",
                frozenset(links),
                "Gemini 请求配对" if zh else "Gemini wants to pair",
                "请核对浏览器里的配对码，仅确认自己的请求。"
                if zh
                else "Check the code and only pair your own device.",
                "核对配对码" if zh else "Check pairing code",
                "setup",
            )
        )
    if approvals:
        # A grouped notice links to just one request. Attribute only that request.
        if item and item.get("id") not in approvals:
            item = None
        source = _label(item.get("source")) if item else ""
        label = activity.get("label") if item and activity and activity.get("status") == "pending" else None
        description = label.removeprefix("待审批 · ") if label and zh else None
        title = "有操作等待审批" if zh else "Approval requested"
        if source:
            title = label or title
            description = ("此请求来自 " if zh else "This request is from ") + source
        result.append(
            Notice(
                "approval",
                frozenset(approvals),
                title,
                description
                or (
                    "请核对操作和项目后再决定。"
                    if zh
                    else "Review the operation and project before allowing."
                ),
                "查看此请求" if zh else "Review this request",
                "approval:" + (item["id"] if item else ""),
            )
        )
    for number, connection in (sessions or {}).items():
        result.append(
            Notice(
                "session",
                frozenset((str(number),)),
                f"编号 {number} 第一次连接！" if zh else f"First request from chat #{number}",
                "要给它起个名字吗？ · " + _label(connection) if zh else "Name this chat? · " + _label(connection),
                "起名或跳过" if zh else "Choose a name or skip",
                f"session:{number}",
            )
        )
    if names:
        cid, original = next(iter(names.items()))
        result.append(
            Notice(
                "name",
                frozenset((cid,)),
                "连接成功，要起个名字吗？" if zh else "Connected! Give it a name?",
                _label(original) or ("新连接" if zh else "New connection"),
                "起名或跳过" if zh else "Choose a name or skip",
                "name:" + cid,
            )
        )
    return tuple(result)


def _fit_description(draw, value):
    # Similar device names often differ only at the end (e.g. numbered profiles).
    if len(value) > 240:
        value = value[:119] + "…" + value[-119:]
    if draw.textlength(value, _font(12, False, not value.isascii())) <= 314 * K:
        return value
    font = _font(12, False, True)
    lo, hi = 0, len(value) // 2
    while lo < hi:
        n = (lo + hi + 1) // 2
        if draw.textlength(value[:n] + "…" + value[-n:], font) <= 314 * K:
            lo = n
        else:
            hi = n - 1
    return value[:lo] + "…" + value[len(value) - lo :]


def render(notice, scale, light, hover):
    from PIL import Image, ImageDraw

    im = shell(WIDTH, HEIGHT, light).copy()
    d = ImageDraw.Draw(im)
    ink, secondary, subtle, over, *_ = LIGHT if light else DARK
    pairing = notice.kind in {"pair", "name", "url"}
    if pairing:
        accent, tint = ("#275bd6", "#eaf1ff") if light else ("#98baff", "#213457")
    else:
        accent, tint = ("#945000", "#fff2d9") if light else ("#ffcc77", "#47351f")
    d.rounded_rectangle(box(16, 16, 52, 52), 12 * K, fill=tint)
    if pairing:
        d.ellipse(box(25, 26, 35, 36), outline=accent, width=2 * K)
        d.line(box(34, 35, 42, 43, 45, 40), fill=accent, width=2 * K, joint="curve")
        d.line(box(38, 39, 41, 36), fill=accent, width=2 * K)
    else:
        d.line(
            box(34, 24, 42, 27, 42, 34, 40, 39, 34, 44, 28, 39, 26, 34, 26, 27, 34, 24),
            fill=accent,
            width=2 * K,
            joint="curve",
        )
        d.line(box(30, 33, 33, 36, 38, 31), fill=accent, width=2 * K, joint="curve")
    text(d, 64, 22, "Gemini Bridge", 11, secondary, True)
    text(d, 64, 43, notice.title, 15, ink, True, limit=206)
    if len(notice.ids) > 1:
        d.rounded_rectangle(box(275, 13, 303, 32), 9 * K, fill=tint)
        text(d, 289, 22, str(min(len(notice.ids), 99)), 11, accent, True, center=True)
    if hover == "close":
        d.ellipse(box(308, 10, 336, 38), fill=over)
    for sign in (1, -1):
        d.line(box(318, 24 + 4 * sign, 326, 24 - 4 * sign), fill=secondary, width=round(1.5 * K))
    text(d, 17, 69, _fit_description(d, notice.description), 12, secondary, limit=314)
    d.rounded_rectangle(box(16, 87, 332, 113), 10 * K, fill=tint if hover == "open" else subtle)
    text(d, 28, 99, notice.action, 12, accent, True)
    d.line(box(312, 96, 316, 100, 312, 104), fill=accent, width=round(1.6 * K), joint="curve")
    return im.resize(
        (round((WIDTH + 2 * PAD) * scale), round((HEIGHT + 2 * PAD) * scale)), Image.Resampling.LANCZOS
    )


def position(work, scale, index, p):
    """Slide in from the right, lifting and settling just above the taskbar."""
    right, bottom = work[2:]
    advance = 1 + (p - 1) ** 3 * 1.65 + (p - 1) ** 2 * 0.65
    x = right - (WIDTH + PAD + 16) * scale * advance
    y = bottom - (HEIGHT + PAD + 16 + index * (HEIGHT + 12)) * scale + (1 - p) ** 2 * 18 * scale
    return round(x), round(y)


class NotificationStack:
    """All HWND and dismissal state lives on the taskbar's message thread."""

    def __init__(self, open_tab, reviewing=None):
        self.open_tab = open_tab
        self.reviewing = reviewing
        self.snapshot = ()
        self.dismissed = set()
        self.cards = {}
        self.atom = None
        self.pressed = None
        self.next_layout = 0

    def visible(self):
        snapshot = self.snapshot
        current = {(n.kind, key) for n in snapshot for key in n.ids}
        self.dismissed.intersection_update(current)
        visible = {}
        for n in snapshot:
            # Defer alerts while the review queue owns the screen, including its
            # closing animation. A request arriving during close is still deliverable.
            if n.kind == "approval" and self.reviewing and self.reviewing():
                continue
            if any((n.kind, key) not in self.dismissed for key in n.ids):
                visible.setdefault(n.kind, n)
        return list(visible.values())

    def dismiss(self, notice):
        self.dismissed.update((notice.kind, key) for key in notice.ids)

    def create(self):
        import win32api
        import win32con as c
        import win32gui as gui

        if not self.atom:
            cls = gui.WNDCLASS()
            cls.lpszClassName = f"BridgeNotice{os.getpid()}"
            cls.hInstance = win32api.GetModuleHandle(None)
            cls.lpfnWndProc = self.message
            cls.hCursor = gui.LoadCursor(0, c.IDC_HAND)
            self.atom = gui.RegisterClass(cls)
        return gui.CreateWindowEx(
            c.WS_EX_LAYERED | c.WS_EX_TOOLWINDOW | c.WS_EX_TOPMOST | 0x08000000,
            self.atom,
            "Gemini Bridge Notification",
            c.WS_POPUP,
            0,
            0,
            0,
            0,
            0,
            0,
            win32api.GetModuleHandle(None),
            None,
        )

    def message(self, hwnd, msg, wp, lp):
        import win32gui as gui
        import win32con as c

        if msg == c.WM_MOUSEACTIVATE:
            return 3
        if msg in (c.WM_LBUTTONDOWN, c.WM_LBUTTONUP, c.WM_NCHITTEST):
            card = next((v for v in self.cards.values() if v.hwnd == hwnd), None)
            hit = card.hit(gui.GetCursorPos()) if card else None
            if msg == c.WM_NCHITTEST:
                return c.HTCLIENT if hit else c.HTTRANSPARENT
            if msg == c.WM_LBUTTONDOWN:
                self.pressed = (hwnd, hit, card.notice) if hit else None
            else:
                pressed, self.pressed = self.pressed, None
                if hit and pressed == (hwnd, hit, card.notice) and card.notice in self.visible():
                    self.dismiss(card.notice)
                    if hit == "open":
                        # Freeze the actual slot, including DPI and any in-flight movement.
                        frame = card.frame or render(card.notice, card.scale, True, hit)
                        card.transfer = Transfer(frame.convert("RGBa"), card.pos, card.scale)
                        self.open_tab(card.notice.tab, card.transfer)
            return 0
        return gui.DefWindowProc(hwnd, msg, wp, lp)

    def update(self, dt, enabled):
        import win32api
        import win32gui as gui
        from .desktop_island import desktop_theme

        shown = self.visible()
        if not shown and not self.cards:
            return False
        now = time.monotonic()
        if now >= self.next_layout:
            bar = gui.FindWindow("Shell_TrayWnd", None)
            work = win32api.GetMonitorInfo(win32api.MonitorFromPoint((0, 0), 1))["Work"]
            scale = (ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(bar)) or 96) / 96
            scale = min(scale, (work[2] - work[0]) / (WIDTH + 32))
            self.layout = work, scale, desktop_theme()
            self.next_layout = now + 0.75
        work, scale, light = self.layout
        pointer = gui.GetCursorPos()
        for n in shown:
            if n.kind not in self.cards:
                self.cards[n.kind] = Card(self.create(), n, len(self.cards))
            self.cards[n.kind].notice = n
            self.cards[n.kind].transfer = None
        # Keep each slot until its previous occupant finishes sliding out.
        scale = min(scale, (work[3] - work[1]) / (len(self.cards) * (HEIGHT + 12) + PAD + 4))
        moving = False
        for slot, (kind, card) in enumerate(list(self.cards.items())):
            index = slot if card.notice in shown else None
            if card.transfer and index is None:
                if not card.transfer.ready.is_set() and now < card.transfer.deadline:
                    moving = True
                    continue
                card.progress = 0
            elif card.step(index, dt, enabled, work, scale, light, pointer):
                moving = True
            if index is None and not card.progress:
                card.backdrop.close()
                gui.DestroyWindow(card.hwnd)
                del self.cards[kind]
                moving = True
        return moving

    def stop(self):
        import win32gui as gui
        import win32api

        for card in self.cards.values():
            card.backdrop.close()
            gui.DestroyWindow(card.hwnd)
        self.cards.clear()
        if self.atom:
            gui.UnregisterClass(self.atom, win32api.GetModuleHandle(None))
            self.atom = None


@dataclass
class Transfer:
    frame: object
    pos: tuple
    scale: float
    ready: threading.Event = field(default_factory=threading.Event)
    deadline: float = field(default_factory=lambda: time.monotonic() + 3)

    @property
    def rect(self):
        x, y = self.pos
        return (x + round(PAD * self.scale), y + round(PAD * self.scale),
                x + round((WIDTH + PAD) * self.scale), y + round((HEIGHT + PAD) * self.scale))


@dataclass
class Card:
    hwnd: int
    notice: Notice
    index: float
    progress: float = 0
    pos: tuple = (0, 0)
    scale: float = 1
    last: tuple = ()
    backdrop: Backdrop = field(default_factory=Backdrop)

    frame: object = None
    transfer: Transfer | None = None

    def hit(self, point):
        x, y = ((a - b) / self.scale - PAD for a, b in zip(point, self.pos))
        if self.progress < 0.7 or not (0 <= x <= WIDTH and 0 <= y <= HEIGHT):
            return None
        return "close" if x >= 304 and y <= 42 else "open"

    def step(self, index, dt, enabled, work, scale, light, pointer):
        import win32gui as gui
        import win32con as c

        opening = index is not None
        if not opening or index != self.index:
            self.backdrop.close()
        self.progress = (
            max(0, min(1, self.progress + dt / (0.39 if opening else -0.24))) if enabled else float(opening)
        )
        if not self.progress:
            return False
        if opening:
            self.index = index + (self.index - index) * math.exp(-14 * dt) if enabled else index
            if abs(index - self.index) < 0.002:
                self.index = index
        old = self.pos
        self.scale = scale
        self.pos = position(work, scale, self.index, self.progress)
        key = (self.notice, scale, light, self.hit(pointer))
        if key != self.last:
            self.frame = render(*key)
            paint_layer(self.hwnd, self.frame, self.pos)
            if not self.last:
                gui.ShowWindow(self.hwnd, c.SW_SHOWNOACTIVATE)
            self.last = key
        elif old != self.pos:
            gui.SetWindowPos(self.hwnd, 0, *self.pos, 0, 0, c.SWP_NOSIZE | c.SWP_NOACTIVATE | c.SWP_NOZORDER)
        if self.progress == 1 and self.index == index:
            self.backdrop.show(
                self.hwnd,
                self.pos,
                (round((WIDTH + 2 * PAD) * scale), round((HEIGHT + 2 * PAD) * scale)),
                round(PAD * scale),
                round(19 * scale),
                light,
            )
        return self.progress < 1 or self.index != index
