"""In-place updater: repository binding, URL whitelist, version handling, apply and rollback."""

import io
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch

from gemini_bridge import __version__, desktop_updater


def _make_zip(path: Path, prefix: str = "Milet-Gemini-Bridge-abc123") -> None:
    files = {
        f"{prefix}/backend/gemini_bridge/__init__.py": '__version__ = "9.9.9"\n',
        f"{prefix}/backend/gemini_bridge/desktop_updater.py": "NEW = True\n",
        f"{prefix}/extension/src/style.css": "body{color:red}\n",
        f"{prefix}/extension/src/api.js": "export const x = 1;\n",
        f"{prefix}/README.md": "readme\n",
    }
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)


class DesktopUpdaterTests(unittest.TestCase):
    def test_repository_is_pinned_to_local_bridge_repo(self):
        self.assertEqual(desktop_updater.REPO_SLUG, "20181112523/Milet-Gemini-Bridge")
        self.assertIn("20181112523/Milet-Gemini-Bridge", desktop_updater.LATEST_RELEASE_API)
        self.assertNotIn("SDAS123F", desktop_updater.LATEST_RELEASE_API)

    def test_download_url_whitelist(self):
        ok_urls = [
            "https://github.com/20181112523/Milet-Gemini-Bridge/releases/download/v0.4.0/pack.zip",
            "https://api.github.com/repos/20181112523/Milet-Gemini-Bridge/zipball/v0.4.0",
            "https://codeload.github.com/20181112523/Milet-Gemini-Bridge/zip/refs/tags/v0.4.0",
        ]
        for url in ok_urls:
            desktop_updater._validate_download_url(url)
        bad_urls = [
            "https://github.com/SDAS123F/Gemini-Bridge-Desktop/releases/download/v0.1.1/pack.zip",
            "https://github.com/20181112523/Milet-Gemini-Bridge.evil/releases/download/v1/x.zip",
            "https://example.com/20181112523/Milet-Gemini-Bridge/releases/download/v1/x.zip",
            "https://github.com/20181112523/Milet-Gemini-Bridge/archive/../evil.zip",
            "https://github.com/20181112523/Milet-Gemini-Bridge/archive/%2e%2e/evil.zip",
            "",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    desktop_updater._validate_download_url(url)

    def test_pick_download_url_skips_browser_extension_archives(self):
        base = "https://github.com/20181112523/Milet-Gemini-Bridge/releases/download/v0.4.0/"
        zipball = "https://api.github.com/repos/20181112523/Milet-Gemini-Bridge/zipball/v0.4.0"
        release = {
            "assets": [
                {"name": "gemini-bridge-chromium.zip", "browser_download_url": base + "gemini-bridge-chromium.zip"},
                {"name": "gemini-bridge-firefox.zip", "browser_download_url": base + "gemini-bridge-firefox.zip"},
                {"name": "gemini-bridge-source.zip", "browser_download_url": base + "gemini-bridge-source.zip"},
            ],
            "zipball_url": zipball,
        }
        self.assertEqual(desktop_updater._pick_download_url(release), base + "gemini-bridge-source.zip")
        release["assets"] = release["assets"][:2]
        self.assertEqual(desktop_updater._pick_download_url(release), zipball)

    def test_version_parsing_and_comparison(self):
        self.assertEqual(desktop_updater.compare_versions("v0.3.1", "0.3.0"), 1)
        self.assertEqual(desktop_updater.compare_versions("0.3.0", "v0.3.0"), 0)
        self.assertEqual(desktop_updater.compare_versions("0.2.9", "0.3.0"), -1)
        self.assertEqual(desktop_updater.compare_versions("0.3.0-rc1", "0.3.0"), -1)
        self.assertEqual(desktop_updater.compare_versions("0.3.0-plus.1", "0.3.0"), 1)

    def test_check_update_uses_cache_and_parses_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def fetcher():
                calls.append(1)
                return {
                    "tag_name": "v0.4.0",
                    "name": "Gemini Bridge 0.4.0",
                    "html_url": "https://github.com/20181112523/Milet-Gemini-Bridge/releases/tag/v0.4.0",
                    "body": "notes",
                    "assets": [],
                    "zipball_url": "https://api.github.com/repos/20181112523/Milet-Gemini-Bridge/zipball/v0.4.0",
                }

            first = desktop_updater.check_update(tmp, current_version="0.3.0", fetcher=fetcher)
            self.assertTrue(first["hasUpdate"])
            self.assertEqual(first["latestVersion"], "0.4.0")
            self.assertEqual(first["downloadUrl"],
                             "https://api.github.com/repos/20181112523/Milet-Gemini-Bridge/zipball/v0.4.0")
            self.assertFalse(first["cached"])
            second = desktop_updater.check_update(tmp, current_version="0.3.0", fetcher=fetcher)
            self.assertTrue(second["cached"])
            self.assertTrue(second["hasUpdate"])
            self.assertEqual(len(calls), 1)
            forced = desktop_updater.check_update(tmp, current_version="0.3.0", fetcher=fetcher, force=True)
            self.assertFalse(forced["cached"])
            self.assertEqual(len(calls), 2)

    def test_check_update_reports_404_as_no_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fetcher():
                raise urllib.error.HTTPError(desktop_updater.LATEST_RELEASE_API, 404, "Not Found", {}, io.BytesIO(b""))

            result = desktop_updater.check_update(tmp, current_version=__version__, fetcher=fetcher)
            self.assertFalse(result["hasUpdate"])
            self.assertEqual(result["error"], "尚未发布可用版本")
            self.assertEqual(result["releaseUrl"], desktop_updater.RELEASES_PAGE_URL)

    def test_rate_limited_api_falls_back_to_release_web_page(self):
        class RateLimitedOpener:
            def open(self, *args, **kwargs):
                raise urllib.error.HTTPError(
                    desktop_updater.LATEST_RELEASE_API, 403, "rate limit", {}, io.BytesIO(b"")
                )

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(desktop_updater, "_build_opener", return_value=RateLimitedOpener()), \
                    patch.object(desktop_updater, "_fetch_latest_release_via_web", return_value={
                        "tag_name": "v0.5.0",
                        "html_url": "https://github.com/20181112523/Milet-Gemini-Bridge/releases/tag/v0.5.0",
                        "body": "",
                        "assets": [],
                    }) as web:
                result = desktop_updater.check_update(tmp, current_version="0.3.0")
            web.assert_called_once()
            self.assertTrue(result["hasUpdate"])
            self.assertEqual(result["latestVersion"], "0.5.0")

    def test_safe_extract_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.zip"
            with zipfile.ZipFile(bad, "w") as zf:
                zf.writestr("ok.txt", "fine")
                zf.writestr("../evil.txt", "nope")
            with self.assertRaises(ValueError):
                desktop_updater._safe_extract_zip(bad, root / "out")
            self.assertFalse((root / "evil.txt").exists())

    def _build_install(self, root: Path) -> Path:
        pkg = root / "site-packages" / "gemini_bridge"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text('__version__ = "0.3.0"\n', encoding="utf-8")
        (pkg / "desktop_updater.py").write_text("OLD = True\n", encoding="utf-8")
        (pkg / "ui_assets").mkdir()
        (pkg / "ui_assets" / "style.css").write_text("body{color:blue}\n", encoding="utf-8")
        (root / "user-data").mkdir()
        (root / "user-data" / "desktop_prefs.json").write_text('{"mode":"serve"}', encoding="utf-8")
        (root / "user-data" / "control.sqlite3").write_bytes(b"user-db")
        return pkg

    def test_apply_update_replaces_package_and_keeps_user_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = self._build_install(root)
            archive = root / "update.zip"
            _make_zip(archive)
            out = desktop_updater.apply_update(
                pkg, "https://github.com/20181112523/Milet-Gemini-Bridge/releases/download/v9.9.9/x.zip",
                downloader=lambda _url, dest: Path(dest).write_bytes(archive.read_bytes()),
            )
            self.assertTrue(out["updated"])
            self.assertEqual(out["version"], "9.9.9")
            self.assertIn("9.9.9", (pkg / "__init__.py").read_text(encoding="utf-8"))
            self.assertIn("NEW = True", (pkg / "desktop_updater.py").read_text(encoding="utf-8"))
            self.assertIn("color:red", (pkg / "ui_assets" / "style.css").read_text(encoding="utf-8"))
            self.assertIn("export const x", (pkg / "ui_assets" / "api.js").read_text(encoding="utf-8"))
            self.assertEqual((root / "user-data" / "desktop_prefs.json").read_text(encoding="utf-8"),
                             '{"mode":"serve"}')
            self.assertEqual((root / "user-data" / "control.sqlite3").read_bytes(), b"user-db")
            self.assertFalse((pkg / "README.md").exists())

    def test_apply_update_rolls_back_when_copy_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = self._build_install(root)
            archive = root / "update.zip"
            _make_zip(archive)
            real_copy = desktop_updater._copy_file
            state = {"calls": 0}

            def flaky_copy(src, dst, created):
                state["calls"] += 1
                if state["calls"] >= 2:
                    raise OSError("disk full")
                return real_copy(src, dst, created)

            with patch.object(desktop_updater, "_copy_file", side_effect=flaky_copy):
                with self.assertRaises(RuntimeError):
                    desktop_updater.apply_update(
                        pkg, "https://github.com/20181112523/Milet-Gemini-Bridge/releases/download/v9.9.9/x.zip",
                        downloader=lambda _url, dest: Path(dest).write_bytes(archive.read_bytes()),
                    )
            self.assertIn('0.3.0', (pkg / "__init__.py").read_text(encoding="utf-8"))
            self.assertIn("OLD = True", (pkg / "desktop_updater.py").read_text(encoding="utf-8"))
            self.assertIn("color:blue", (pkg / "ui_assets" / "style.css").read_text(encoding="utf-8"))
            self.assertFalse((pkg / "ui_assets" / "api.js").exists())

    def test_relaunch_command_targets_cli_app(self):
        cmd = desktop_updater.relaunch_command(Path("C:/fake/gemini_bridge"))
        self.assertIn("-m", cmd)
        self.assertEqual(cmd[cmd.index("-m") + 1], "gemini_bridge.cli")
        self.assertEqual(cmd[-1], "app")
        captured = {}
        ok = desktop_updater.schedule_relaunch(
            Path("C:/fake/gemini_bridge"), launcher=lambda args, flags: captured.update(args=args, flags=flags)
        )
        self.assertTrue(ok)
        self.assertEqual(captured["args"][1], "-c")
        self.assertIn("gemini_bridge.cli", captured["args"][2])
        self.assertIn("app", captured["args"][2])


if __name__ == "__main__":
    unittest.main()
