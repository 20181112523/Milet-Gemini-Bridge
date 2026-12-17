"""Native Gemini conversation controls, using the web island's capsule material."""

from .island_view import DARK, HEADER, K, LIGHT, PAD, PILL, box, orbit, shell, text

DOT_X = 16


def chat_width(available, field_width, scale):
    # Keep a small gutter even when input-area spans the entire conversation.
    return max(PILL, min(round(field_width / scale), int(available / scale) - 24))


def _capsule(width, light):
    """Stretch a blank middle strip without recomputing the shadow on every flight frame."""
    from PIL import Image

    base = shell(PILL, HEADER, light)
    side = base.width // 2
    result = Image.new("RGBA", ((width + 2 * PAD) * K, base.height))
    result.paste(base.crop((0, 0, side, base.height)))
    result.paste(base.crop((side, 0, base.width, base.height)), (result.width - side, 0))
    if result.width > base.width:
        strip = base.crop((side, 0, side + 1, base.height))
        result.paste(strip.resize((result.width - base.width, base.height)), (side, 0))
    return result


def render_chat_bar(width, scale, online, zh, count, light, info, hover, phase, high, progress):
    from PIL import Image, ImageDraw

    ink, sec, _, over, _, blue, ok, warn, danger, *_ = LIGHT if light else DARK
    project, activity = info
    project = project or ("设置" if zh else "Settings")
    if count:
        activity = f"{count} 待审批" if zh else f"{count} pending"
    elif not online:
        activity = "离线" if zh else "Offline"
    image = _capsule(width, light)
    if phase is not None:
        orbit(image, width, phase, high, 0, 1)
    mix = min(1, max(0, (progress - 0.18) / 0.48))
    if mix < 1:
        brand = image.copy()
        text(ImageDraw.Draw(brand), (width - PILL) / 2 + 14, 16, "Gemini Bridge", 12.5, ink, True)
    d = ImageDraw.Draw(image)
    # Preserve all three click targets when labels no longer fit.
    show_project = width >= 300
    settings = width - (min(150, max(86, round(width * 0.23))) if show_project else 36)
    notes = settings - 32
    hits = {
        "activity": (0, 0, notes, HEADER),
        "notes": (notes, 0, settings, HEADER),
        "settings": (settings, 0, width, HEADER),
    }
    history_end = (100 if zh else 108) if width >= 215 else 53
    if hover in hits:
        left, _, right, _ = hits[hover]
        if hover == "activity":
            right = min(history_end, notes)
        d.rounded_rectangle(box(left + 3, 4, right - 3, 30), radius=12 * K, fill=over)
    color = (danger if high else warn) if count else ok if online else sec
    d.ellipse(box(DOT_X - 3.5, 13.5, DOT_X + 3.5, 20.5), fill=color)
    d.arc(box(29, 11, 41, 23), -148, 179, fill=sec, width=4)
    d.line(box(29, 11, 29, 15, 33, 15), fill=sec, width=4)
    d.line(box(35, 13, 35, 17, 38, 19), fill=sec, width=4)
    if width >= 215:
        text(d, 47, 16, "最近记录" if zh else "Recent", 11.5, ink, True)
    if activity and notes - history_end >= 44:
        center = max(width / 2, history_end + 20)
        limit = 2 * min(center - history_end, notes - center) - 12
        if limit < 36:
            center, limit = (history_end + notes) / 2, notes - history_end - 12
        text(d, center, 16, activity, 11.5, color if count else blue, True, limit=limit, center=True)
    x = notes + 16
    d.rounded_rectangle(box(x - 6, 11, x + 6, 21), radius=3 * K, outline=sec, width=4)
    d.line(box(x - 3, 20, x - 4, 24, x + 1, 20), fill=sec, width=4)
    for y, knob in ((14, 18), (20, 13)):
        d.line(box(settings + 9, y, settings + 22, y), fill=sec, width=4)
        d.ellipse(box(settings + knob - 2, y - 2, settings + knob + 2, y + 2), fill=sec)
    if show_project:
        text(d, settings + 29, 16, project, 11.5, ink, True, limit=width - settings - 40)
    if mix < 1:
        image = Image.blend(brand, image, mix * mix * (3 - 2 * mix))
    return image.resize(
        (round((width + 2 * PAD) * scale), round((HEADER + 2 * PAD) * scale)), Image.Resampling.LANCZOS
    ), hits
