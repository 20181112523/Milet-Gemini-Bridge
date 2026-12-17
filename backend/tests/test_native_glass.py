import sys
import unittest
from unittest.mock import patch

from gemini_bridge.island_view import HEADER, shell, box
from gemini_bridge.native_glass import Backdrop, set_blur


class GlassTests(unittest.TestCase):
    def test_unavailable_window_is_safe(self):
        self.assertFalse(set_blur(0, True))

    @unittest.skipUnless(sys.platform == "win32", "Desktop renderer")
    def test_cached_translucent_gradient_keeps_shadow_and_solid_bar(self):
        for light in (True, False):
            for w, h in [(304, 128), (348, 124)]:
                card = shell(w, h, light)
                self.assertIs(card, shell(w, h, light))
                top = card.getpixel(box(80, 12))
                bottom = card.getpixel(box(80, h - 12))
                self.assertNotEqual(top, bottom)
                for pixel in (top, bottom):
                    self.assertTrue(205 <= pixel[3] < 255)
                self.assertLess(card.getpixel(box(1, 1))[3], 100)
            self.assertEqual(shell(112, HEADER, light).getpixel(box(56, 17))[3], 255)

    @unittest.skipUnless(sys.platform == "win32", "Win32 backdrop")
    def test_accent_rectangle_stays_inside_rounded_hover_card(self):
        with (
            patch("win32gui.IsWindow", return_value=True),
            patch("win32gui.CreateWindowEx", return_value=999),
            patch("gemini_bridge.native_glass.round_window", return_value=True),
            patch("gemini_bridge.native_glass.set_blur", return_value=True),
            patch("win32gui.SetWindowPos") as show,
        ):
            Backdrop().show(1, (0, 0), (656, 304), 24, 38, True)
            x, y, w, h = show.call_args.args[2:6]
            self.assertLess((62 - x) ** 2 + (62 - y) ** 2, 38 ** 2)
            self.assertEqual((w + 2 * x, h + 2 * y), (656, 304))

    @unittest.skipUnless(sys.platform == "win32", "Win32 backdrop")
    def test_blur_unavailable_keeps_only_the_painted_surface(self):
        with (
            patch("win32gui.IsWindow", return_value=True),
            patch("win32gui.CreateWindowEx", return_value=999) as create,
            patch("win32gui.DestroyWindow") as destroy,
            patch("win32gui.SetWindowPos") as show,
            patch("gemini_bridge.native_glass.set_blur", return_value=False),
        ):
            plane = Backdrop()
            for _ in range(2):
                plane.show(1, (20, 20), (328, 152), 12, 19, False)
            create.assert_called_once()
            destroy.assert_called_once_with(999)
            show.assert_not_called()
