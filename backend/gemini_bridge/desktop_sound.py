"""Windows 原生提示音合成与异步播放。"""

from __future__ import annotations

import io
import math
import struct
import threading
import wave

try:
    import winsound
except ImportError:
    winsound = None

_NOTES = {
    "high": ((660.0, 0.09), (880.0, 0.09), (1174.66, 0.14)),
    "normal": ((587.33, 0.10), (880.0, 0.14)),
    "done": ((523.25, 0.08), (659.25, 0.08), (783.99, 0.15)),
}


def normalize_volume(value) -> int:
    try:
        vol = int(round(float(value)))
    except (TypeError, ValueError):
        return 80
    return max(0, min(100, vol))


def build_chime_wav(level: str = "normal", volume: int = 80) -> bytes:
    vol = normalize_volume(volume)
    rate = 22050
    gain = (vol / 100.0) * 0.28
    notes = _NOTES.get(level, _NOTES["normal"])
    frames = bytearray()
    for freq, dur in notes:
        total = int(rate * dur)
        attack = max(1, int(rate * 0.008))
        release = max(1, int(rate * 0.035))
        for i in range(total):
            if i < attack:
                env = i / attack
            elif i > total - release:
                env = max(0.0, (total - i) / release)
            else:
                env = 1.0
            t = i / rate
            sample = math.sin(2.0 * math.pi * freq * t) + 0.22 * math.sin(4.0 * math.pi * freq * t)
            pcm = int(max(-32767, min(32767, sample * gain * env * 32767)))
            frames.extend(struct.pack("<h", pcm))
        frames.extend(b"\x00\x00" * int(rate * 0.02))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def play_chime(level: str = "normal", volume: int = 80) -> bool:
    vol = normalize_volume(volume)
    if vol <= 0 or winsound is None:
        return False
    wav_bytes = build_chime_wav(level=level, volume=vol)

    def _worker():
        try:
            winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        except Exception:
            pass

    threading.Thread(target=_worker, name="bridge-desktop-chime", daemon=True).start()
    return True
