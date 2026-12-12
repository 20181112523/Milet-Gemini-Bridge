"""Unit tests for shared UI language preference & Native Messaging sync."""

import os
import tempfile
import unittest
from pathlib import Path
from string import Formatter
from types import SimpleNamespace
from unittest.mock import patch

from gemini_bridge import native_host
from gemini_bridge.i18n import (
    SUPPORTED_LANGS,
    detect_system_lang,
    load_ui_lang_pref,
    normalize_lang_pref,
    resolve_lang,
    save_ui_lang_pref,
    t,
)
from gemini_bridge.locales import CATALOGS


class I18nTests(unittest.TestCase):
    def test_catalog_key_and_placeholder_parity(self):
        def placeholders(message):
            return {field for _, field, _, _ in Formatter().parse(message) if field is not None}

        english, chinese = CATALOGS["en"], CATALOGS["zh-CN"]
        self.assertEqual(english.keys(), chinese.keys())
        for key in english:
            with self.subTest(key=key):
                self.assertEqual(placeholders(english[key]), placeholders(chinese[key]))

    def test_translation_fallback_and_state_preference(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            save_ui_lang_pref(state, "zh-CN")
            self.assertEqual(t("command.allow_similar", directory=state, prefix="npm"), "允许同类 (npm)")
            self.assertEqual(
                t("command.allow_similar", lang="en", directory=state, prefix="npm"), "Allow similar (npm)"
            )
            self.assertEqual(t("missing.key", directory=state), "missing.key")
            with patch.dict(CATALOGS, {"zh-CN": {}}):
                self.assertEqual(t("command.allow_all", directory=state), "Allow all commands")

    def test_corrupted_preference_falls_back_and_can_be_reset(self):
        with tempfile.TemporaryDirectory() as tmp, patch("gemini_bridge.i18n.detect_system_lang", return_value="en"):
            state = Path(tmp)
            (state / "ui_prefs.json").write_text("{broken", encoding="utf-8")
            self.assertEqual(load_ui_lang_pref(state), "auto")
            self.assertEqual(t("command.allow_all", directory=state), "Allow all commands")
            save_ui_lang_pref(state, "zh-CN")
            self.assertEqual(load_ui_lang_pref(state), "zh-CN")

    def test_normalize_lang_pref(self):
        self.assertEqual(normalize_lang_pref(None), "auto")
        self.assertEqual(normalize_lang_pref("auto"), "auto")
        self.assertEqual(normalize_lang_pref("zh"), "zh-CN")
        self.assertEqual(normalize_lang_pref("zh_CN"), "zh-CN")
        self.assertEqual(normalize_lang_pref("zh-Hans"), "zh-CN")
        self.assertEqual(normalize_lang_pref("en-US"), "en")
        self.assertEqual(normalize_lang_pref("fr-FR"), "auto")
        with self.assertRaises(ValueError):
            normalize_lang_pref("fr-FR", strict=True)

    def test_detect_system_lang_from_env(self):
        with patch("sys.platform", "linux"), patch.dict(os.environ, {"LC_ALL": "zh_CN.UTF-8"}, clear=True):
            self.assertEqual(detect_system_lang(), "zh-CN")
            self.assertEqual(resolve_lang("auto"), "zh-CN")
            self.assertEqual(resolve_lang("en"), "en")
        with patch("sys.platform", "linux"), patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "en_US.UTF-8"}, clear=True):
            self.assertEqual(detect_system_lang(), "en")
            self.assertEqual(resolve_lang("auto"), "en")
            self.assertEqual(resolve_lang("zh-CN"), "zh-CN")

    def test_windows_auto_uses_ui_language_before_environment(self):
        kernel32 = SimpleNamespace(GetUserDefaultUILanguage=lambda: 0x0804)
        with (
            patch("sys.platform", "win32"),
            patch("gemini_bridge.i18n.ctypes.windll", SimpleNamespace(kernel32=kernel32), create=True),
            patch.dict(os.environ, {"LANG": "en_US.UTF-8"}, clear=True),
        ):
            self.assertEqual(resolve_lang("auto"), "zh-CN")
            kernel32.GetUserDefaultUILanguage = lambda: 0x0409
            self.assertEqual(resolve_lang("auto"), "en")

    def test_native_host_prefs_set_language_works_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.assertEqual(load_ui_lang_pref(state), "auto")

            reply = native_host.dispatch({"v": 1, "op": "prefs.setLanguage", "lang": "en"}, directory=state)
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["data"]["uiLanguage"]["pref"], "en")
            self.assertEqual(reply["data"]["uiLanguage"]["effective"], "en")
            self.assertEqual(reply["data"]["uiLanguage"]["supported"], list(SUPPORTED_LANGS))

            dash = native_host.dispatch({"v": 1, "op": "dashboard.get"}, directory=state)
            self.assertTrue(dash["ok"])
            self.assertTrue(dash["data"]["capabilities"]["uiLanguage"])
            self.assertEqual(dash["data"]["uiLanguage"]["pref"], "en")
            self.assertEqual(dash["data"]["uiLanguage"]["effective"], "en")

            save_ui_lang_pref(state, "zh-CN")
            self.assertEqual(load_ui_lang_pref(state), "zh-CN")

            bad = native_host.dispatch({"v": 1, "op": "prefs.setLanguage", "lang": "xx-XX"}, directory=state)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"]["code"], "invalid_request")
            self.assertEqual(bad["error"]["message"], "不支持的语言：'xx-XX'")

    def test_save_ui_lang_pref_creates_missing_parent_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "fresh" / "state"
            self.assertFalse(nested.exists())
            with self.assertRaises(ValueError):
                save_ui_lang_pref(nested, "xx-XX")
            self.assertFalse(nested.exists())
            saved = save_ui_lang_pref(nested, "en")
            self.assertEqual(saved, "en")
            self.assertTrue((nested / "ui_prefs.json").is_file())
            self.assertEqual(load_ui_lang_pref(nested), "en")


if __name__ == "__main__":
    unittest.main()
