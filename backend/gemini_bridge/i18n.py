"""Shared UI language preference and OS locale detection for Gemini Bridge.

Single source of truth for both the browser extension (via Native Messaging)
and the desktop companion (via in-process dispatch).
"""

from __future__ import annotations

import ctypes
import locale
import os
import sys
from pathlib import Path

from .locales import CATALOGS
from .settings import read_json, write_json

SUPPORTED_LANGS: tuple[str, ...] = tuple(CATALOGS)
UI_PREFS_FILENAME = "ui_prefs.json"


def _match_supported(raw: str) -> str | None:
    text = raw.strip().replace("_", "-")
    if not text:
        return None
    lower = text.lower()
    if lower in ("auto", "system", "default"):
        return "auto"
    for code in SUPPORTED_LANGS:
        if lower == code.lower():
            return code
    primary = lower.split("-", 1)[0]
    if primary == "zh":
        return "zh-CN"
    if primary == "en":
        return "en"
    return None


def normalize_lang_pref(raw: object, *, strict: bool = False, directory: Path | None = None) -> str:
    """Normalize a language preference to 'auto' or a supported locale code."""
    if raw is None:
        return "auto"
    if not isinstance(raw, str):
        if strict:
            raise ValueError(t("i18n.lang_type", directory=directory))
        return "auto"
    matched = _match_supported(raw)
    if matched is not None:
        return matched
    if strict:
        raise ValueError(t("i18n.unsupported_lang", directory=directory, value=raw))
    return "auto"


def detect_system_lang() -> str:
    """Detect the OS UI language and map it to a supported locale code."""
    if sys.platform == "win32":
        try:
            lang_id = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
            # Primary language ID 0x04 = LANG_CHINESE
            if (lang_id & 0x3FF) == 0x04:
                return "zh-CN"
            return "en"
        except Exception:
            pass
    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = (os.environ.get(env_key) or "").strip()
        if not val or val.upper() in ("C", "POSIX", "C.UTF-8"):
            continue
        code = val.split(".", 1)[0].split("@", 1)[0]
        matched = _match_supported(code)
        if matched and matched != "auto":
            return matched
        return "en"
    try:
        loc = locale.getlocale()[0] or ""
        if loc:
            matched = _match_supported(loc)
            if matched and matched != "auto":
                return matched
    except Exception:
        pass
    return "en"


def resolve_lang(pref: str | None = None) -> str:
    """Resolve an effective locale code from a preference ('auto' -> OS locale)."""
    norm = normalize_lang_pref(pref)
    if norm == "auto":
        return detect_system_lang()
    return norm


def _read_prefs(directory: Path) -> dict:
    try:
        data = read_json(Path(directory) / UI_PREFS_FILENAME, {})
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def load_ui_lang_pref(directory: Path | None) -> str:
    """Load persisted UI language preference from <state_dir>/ui_prefs.json."""
    if directory is None:
        return "auto"
    try:
        return normalize_lang_pref(_read_prefs(directory).get("uiLang"))
    except OSError:
        return "auto"


def save_ui_lang_pref(directory: Path, raw_pref: object) -> str:
    """Validate and persist UI language preference into <state_dir>/ui_prefs.json."""
    pref = normalize_lang_pref(raw_pref, strict=True, directory=directory)
    folder = Path(directory)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / UI_PREFS_FILENAME
    existing = _read_prefs(folder)
    existing["uiLang"] = pref
    write_json(target, existing)
    return pref


def ui_language_payload(directory: Path | None) -> dict:
    """Return the Native Messaging / dashboard uiLanguage payload."""
    pref = load_ui_lang_pref(directory)
    return {
        "pref": pref,
        "effective": resolve_lang(pref),
        "supported": list(SUPPORTED_LANGS),
    }


def t(key: str, *, lang: str | None = None, directory: Path | None = None, **kwargs) -> str:
    """Translate UI text, falling back to English and then to the key itself."""
    effective = resolve_lang(lang if lang is not None else load_ui_lang_pref(directory))
    template = CATALOGS[effective].get(key, CATALOGS["en"].get(key))
    return key if template is None else template.format(**kwargs)
