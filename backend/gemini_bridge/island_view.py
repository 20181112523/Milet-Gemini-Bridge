"""Windows equivalent of bridge_overlay.js .gb-bar[data-island] and .gb-apr."""

from functools import lru_cache
from pathlib import Path
import os
import math
import unicodedata

from .island_motion import motion

PAD = 12
CARD = 342
PILL = 112
WIDE = 222
HEADER = 34
GAP = 8
K = 3

# Match the extension's --ink, --ink-sec, --bg-elev, --bg-hover, --bg-deep,
# --cobalt, --ok, --warn, --danger and compact island border.
DARK = (
    "#f1f3f8",
    "#b9c0ce",
    "#22252e",
    "#2b2f3a",
    "#101217",
    "#3b71f3",
    "#6fd8a0",
    "#f5c96e",
    "#f48c84",
    "#090a0e",
    "#494a4d",
)
LIGHT = (
    "#11141c",
    "#485060",
    "#ebf0f8",
    "#e1e8f3",
    "#f3f6fb",
    "#3367e8",
    "#1d7a4a",
    "#9f5900",
    "#c5221f",
    "#ffffff",
    "#c5c7cc",
)


def placement(rect, size, scale, anchor):
    left, top, right, bottom = rect
    w, h = size
    pad = round(PAD * scale)
    if right - left < w - pad * 2 or bottom - top < h - pad * 2:
        return None
    x = round(left + (right - left) * anchor[0] - w / 2)
    y = round(top + (bottom - top) * anchor[1] - pad)
    return max(left - pad, min(x, right - w + pad)), max(top - pad, min(y, bottom - h + pad))


@lru_cache(maxsize=32)
def _font(size, bold, cjk):
    from PIL import ImageFont

    name = ("msyhbd.ttc" if bold else "msyh.ttc") if cjk else ("seguisb.ttf" if bold else "segoeui.ttf")
    return ImageFont.truetype(str(Path(os.environ["WINDIR"]) / "Fonts" / name), round(size * K))


def box(*coords):
    return tuple(round((v + PAD) * K) for v in coords)


def text(d, x, y, value, size=13, color="white", bold=False, limit=None, center=False):
    value = str(value)
    clean = "".join(c if not unicodedata.category(c).startswith("C") else " " for c in value[:240])
    font = _font(size, bold, not clean.isascii())
    shown = clean
    if limit and (len(value) > 240 or d.textlength(shown, font) > limit * K):
        lo, hi = 0, len(shown)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if d.textlength(shown[:mid] + "…", font) <= limit * K:
                lo = mid
            else:
                hi = mid - 1
        shown = shown[:lo] + "…"
    d.text(box(x, y), shown, fill=color, font=font, anchor="mm" if center else "lm")
    return shown == value


@lru_cache(maxsize=20)
def shell(w, h, light):
    from PIL import Image, ImageDraw, ImageFilter

    bg, edge = (LIGHT if light else DARK)[-2:]
    image = Image.new("RGBA", ((w + 2 * PAD) * K, (h + 2 * PAD) * K))
    radius = K * (17 if h == HEADER else 19)
    ImageDraw.Draw(image).rounded_rectangle(
        box(0, 3, w, h + 3), radius, fill=(15, 23, 42, 43) if light else (0, 0, 0, 108)
    )
    image = image.filter(ImageFilter.GaussianBlur(4 * K))
    if h != HEADER:
        # A soft vertical tint remains legible even without compositor blur.
        # Cache the material before adding text or applying the genie mesh.
        tint = Image.new("RGBA", image.size)
        brush = ImageDraw.Draw(tint)
        start, end = (
            ((255, 255, 255, 236), (239, 246, 255, 211)) if light else ((43, 47, 58, 226), (18, 20, 28, 218))
        )
        for row in range(h * K + 1):
            p = row / (h * K)
            color = tuple(round(a + (b - a) * p) for a, b in zip(start, end))
            y = PAD * K + row
            brush.line((PAD * K, y, (PAD + w) * K, y), fill=color)
        mask = Image.new("L", image.size)
        ImageDraw.Draw(mask).rounded_rectangle(box(0, 0, w, h), radius, fill=255)
        image.paste(tint, mask=mask)
        d = ImageDraw.Draw(image)
        d.rounded_rectangle(
            box(0, 0, w, h), radius, outline=(174, 189, 211, 148) if light else (128, 144, 172, 126), width=K
        )
        d.rounded_rectangle(
            box(1, 1, w - 1, h - 1),
            radius - K,
            outline=(255, 255, 255, 225) if light else (76, 82, 96, 185),
            width=K,
        )
        return image
    ImageDraw.Draw(image).rounded_rectangle(box(0, 0, w, h), radius, fill=bg, outline=edge, width=K)
    return image


def contour(w, phase, stretch, direction):
    r = HEADER / 2
    line = w - 2 * r
    half = line + math.pi * r
    length = phase % 1 * 2 * half
    t = length % half
    if t < line:
        x, y = r + t, 0
    else:
        a = (t - line) / r
        x, y = w - r + r * math.sin(a), r - r * math.cos(a)
    if length >= half:
        x, y = w - x, 2 * r - y
    # Keep the leading edge round and taper toward the trailing edge.
    u = 1 - x / w if direction > 0 else x / w
    taper = u * u * (3 - 2 * u)
    squeeze = stretch * (0.50 * taper - 0.06) if stretch > 0 else stretch * 0.38
    return box(x, r + (y - r) * (1 - squeeze))


@lru_cache(maxsize=32)
def liquid_shell(w, light, stretch, direction):
    from PIL import Image, ImageDraw, ImageFilter

    bg, edge = (LIGHT if light else DARK)[-2:]
    image = Image.new("RGBA", ((w + 2 * PAD) * K, (HEADER + 2 * PAD) * K))
    points = [box(x, y) for x, y in motion("capsuleOutline", w, HEADER, stretch, direction)]
    shadow = (15, 23, 42, 43) if light else (0, 0, 0, 108)
    ImageDraw.Draw(image).polygon([(x, y + 3 * K) for x, y in points], fill=shadow)
    image = image.filter(ImageFilter.GaussianBlur(4 * K))
    ImageDraw.Draw(image).polygon(points, fill=bg, outline=edge, width=K)
    return image


def orbit(d, w, phase, high, stretch, direction):
    """Sweep the web island's highlight around the capsule perimeter."""

    def point(offset):
        return contour(w, phase + offset, stretch, direction)

    from PIL import Image, ImageDraw, ImageFilter

    glow = Image.new("RGBA", d.size)
    brush = ImageDraw.Draw(glow)
    base, tip = ((235, 92, 82), (255, 180, 160)) if high else ((59, 113, 243), (168, 208, 255))
    previous = point(-0.36)
    for i in range(1, 97):
        current = point(-0.36 + 0.46 * i / 96)
        strength = math.sin(math.pi * i / 96) ** 2
        color = tuple(round(a + (b - a) * strength**3) for a, b in zip(base, tip))
        brush.line([previous, current], fill=(*color, round(255 * strength)), width=5)
        previous = current
    d.alpha_composite(glow.filter(ImageFilter.GaussianBlur(2 * K)))
    d.alpha_composite(glow)


def bar_layout(reveal, stretch, direction):
    base = round(PILL + (WIDE - PILL) * reveal)
    extra_width = round(38 * stretch)
    w = base + extra_width
    offset = round(extra_width * (0.5 + direction * 0.22)) if stretch > 0 else round(extra_width / 2)
    return base, w, offset, offset + base - WIDE + 114


def bar_origin(position, size, reveal, stretch, direction):
    """Resolve the painted status dot after the flight and liquid transforms."""
    _, w, offset, dot = bar_layout(reveal, stretch, direction)
    # The compact brand has no dot until the status text clears the brand mask.
    u = (PAD + dot) / (w + 2 * PAD) if dot >= offset + 109 else 0.5
    return position[0] + round(size[0] * u), position[1] + round(size[1] / 2)


def render_bar(
    scale,
    reveal,
    online,
    zh,
    demo,
    count,
    light,
    phase=None,
    high=False,
    stretch=0,
    direction=1,
    needs_pair=False,
):
    from PIL import Image, ImageDraw

    ink, sec, _, _, _, blue, ok, warn, danger, _, _ = LIGHT if light else DARK
    base, w, offset, dot_x = bar_layout(reveal, stretch, direction)
    im = (liquid_shell(w, light, stretch, direction) if stretch else shell(w, HEADER, light)).copy()
    d = ImageDraw.Draw(im)
    if phase is not None:
        orbit(im, w, phase, high, stretch, direction)
    text(d, offset + 14, 16, "Gemini Bridge", 12.5, ink, True)
    if reveal > 0.45:
        extra = Image.new("RGBA", im.size)
        layer = ImageDraw.Draw(extra)
        x = offset + base - WIDE
        if needs_pair and not count and not demo:
            layer.ellipse(box(dot_x - 3, 14, dot_x + 3, 20), fill=warn)
            layer.line(box(x + 124, 11, x + 124, 23), fill=sec, width=2)
            pill_bg = "#eaf1ff" if light else "#172344"
            pill_fg = "#275bd6" if light else "#9cc0ff"
            layer.rounded_rectangle(
                box(x + 131, 6, x + 216, 28),
                11 * K,
                fill=pill_bg,
                outline=blue,
                width=K,
            )
            text(layer, x + 173.5, 16.5, "配对 Gemini" if zh else "Pair Gemini", 11, pill_fg, True, center=True)
        else:
            dot = (danger if high else blue) if count else ok if online else warn
            layer.ellipse(box(dot_x - 3, 14, dot_x + 3, 20), fill=dot)
            label = (
                (f"{count} 待审批" if zh else f"{count} pending")
                if count
                else (
                    ("预览" if zh else "Demo")
                    if demo
                    else ("在线" if zh else "Online")
                    if online
                    else ("离线" if zh else "Offline")
                )
            )
            text(layer, x + 124, 16, label, 11.5, sec, True, limit=58)
            layer.line(box(x + 186, 10, x + 186, 24), fill=sec, width=2)
            for row, knob in [(13, 204), (20, 198)]:
                layer.line(box(x + 194, row, x + 208, row), fill=sec, width=4)
                layer.ellipse(box(x + knob - 2, row - 2, x + knob + 2, row + 2), fill=sec)
        extra.paste((0, 0, 0, 0), (0, 0, round((PAD + offset + 106) * K), extra.height))
        im = Image.blend(im, Image.alpha_composite(im, extra), min(1, (reveal - 0.45) / 0.55))
    return im.resize(
        (round((w + 2 * PAD) * scale), round((HEADER + 2 * PAD) * scale)), Image.Resampling.LANCZOS
    )
