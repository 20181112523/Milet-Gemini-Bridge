import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gemini_bridge.chat_bar import chat_width, render_chat_bar
from gemini_bridge.desktop_island import (
    DesktopIsland,
    LiquidMotion,
    MinimizeFlight,
    Shuttle,
    approach,
    composer_dock,
    cursor_pos,
    sidebar_inset,
)
from gemini_bridge.island_view import HEADER, bar_origin, box, contour, placement, render_bar
from gemini_bridge.taskbar import slot


class IslandTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows fonts")
    def test_chat_bar_keeps_all_actions_on_narrow_and_high_dpi_windows(self):
        island = DesktopIsland(Path("."), Mock(), demo=True)
        island.demo = False
        for scale, available, field, width in (
            (2, 1800, 1320, 660),
            (1.25, 350, 500, 256),
            (1, 128, 120, 112),
        ):
            self.assertEqual(chat_width(available, field, scale), width)
            island.bar_width = width
            island.geometry = ((-800, 480), scale)
            island.image, island.hits = render_chat_bar(
                width, scale, True, True, 0, True, ("A" * 150, "执行了一条命令"), None, None, False, 1
            )
            self.assertEqual(island.image.width, round((width + 24) * scale))
            self.assertEqual(set(island.hits), {"activity", "notes", "settings"})
            for tab, (left, _, right, _) in island.hits.items():
                point = (-800 + round((12 + (left + right) / 2) * scale), 480 + round(29 * scale))
                self.assertEqual(island.hit(point), tab)
                island.action(tab)
                self.assertEqual(island.show_console.call_args.kwargs["tab"], tab)

    @unittest.skipUnless(sys.platform == "win32", "Windows foreground tracking")
    def test_chat_bar_lands_clear_of_the_editor_and_stays_until_home(self):
        import win32con as c

        island = DesktopIsland(Path("."), None, demo=True)
        island.hwnd = 10
        island.checked = (42, 7)
        island.layout_target = (42, 7, 2)
        island.theme_check = 100
        island.chat_info = ("Bridge", "执行了一条命令")
        target = ((0, 0, 2200, 1700), 2)
        with (
            patch("win32gui.GetCursorPos", return_value=(0, 0)),
            patch("win32gui.SetWindowPos"),
            patch("win32gui.GetWindowLong", return_value=c.WS_EX_TOPMOST),
            patch("gemini_bridge.desktop_island.paint_layer"),
            patch("gemini_bridge.desktop_island.time.monotonic", return_value=1) as clock,
        ):
            island.refresh(target)
            compact = island.image.width
            island.composer = (island.layout_target, (106, 204, 1320), 1)
            widths = []
            for index in range(1, 91):
                clock.return_value = 1 + index / 60
                island.refresh(target)
                widths.append(island.image.width)
            self.assertTrue(any(compact < w < 1368 for w in widths))
            self.assertEqual(widths[-5:], [1368] * 5)
            (x, y), _ = island.geometry
            self.assertGreater(y + 24, 1700 - 106)
            self.assertEqual(island.dot_center, (x + 56, y + 58))
            self.assertIn("activity", island.hits)
            island.motion = False
            island.composer = (island.layout_target, (40, 204, 1320), 2.5)
            island.refresh(target)
            self.assertLess(island.geometry[0][1] + island.image.height - 24, 1700 - 40 - 204)
            island.composer = (island.layout_target, (), 2.5)
            island.refresh(target)
            self.assertEqual(island.image.width, compact)
            self.assertEqual(set(island.hits), {"toggle"})

    @unittest.skipUnless(sys.platform == "win32", "Windows island")
    def test_minimize_uses_current_frame_and_tracks_moving_dot_on_either_edge(self):
        from PIL import Image

        image = Image.new("RGBA", (270, 116), "white")
        flight = MinimizeFlight((42, 7), image, (-900, 140), 1)
        flight.started = 1
        self.assertEqual(flight.frame((600, 950), 1), (image, (-900, 140)))
        for y in (20, 950):
            middle, (x, top) = flight.frame((600, y), 1.2)
            self.assertTrue(-900 < x < 600)
            self.assertTrue(min(140, y) < top < max(140, y))
            self.assertTrue(1 < middle.width < image.width)
            self.assertTrue(1 < middle.height < image.height)
            final, position = flight.frame((518, y), 1.41)
            self.assertEqual(final.size, (1, 1))
            self.assertEqual(position, (518, y))

    @unittest.skipUnless(sys.platform == "win32", "Windows foreground tracking")
    def test_only_a_confirmed_minimize_of_the_visible_client_can_start_a_flight(self):
        import win32con as c
        from PIL import Image

        island = DesktopIsland(Path("."), None, demo=True)
        island.hwnd = 10
        island.checked = (88, 23)  # Foreground window has already changed.
        island.taskbar_dot = lambda: (700, 950)
        island.image = Image.new("RGBA", (160, 70), "white")
        with (
            patch("win32gui.IsWindowVisible", return_value=True) as visible,
            patch("win32gui.IsIconic", return_value=False) as iconic,
            patch("win32gui.ShowWindow") as show,
            patch("win32gui.GetCapture", return_value=0),
            patch("win32process.GetWindowThreadProcessId", return_value=(3, 7)) as identity,
            patch("gemini_bridge.desktop_island.paint_layer") as paint,
            patch("gemini_bridge.desktop_island.time.monotonic", return_value=1) as clock,
        ):

            def lose_focus():
                island.visible_client = (42, 7)
                island.geometry = ((200, 140), 1)
                island.refresh(None)

            lose_focus()
            show.assert_called_with(10, c.SW_HIDE)
            clock.return_value = 1.2
            island.refresh(None)
            self.assertIsNone(island.departure)
            visible.return_value = False
            lose_focus()  # Exit
            visible.return_value = True
            iconic.return_value = True
            identity.return_value = (3, 99)
            lose_focus()  # Reused HWND
            identity.return_value = (3, 7)
            island.motion = False
            lose_focus()
            paint.assert_not_called()
            island.motion = True
            iconic.return_value = False
            lose_focus()
            clock.return_value = 1.24
            iconic.return_value = True
            island.refresh(None)
            iconic.assert_called_with(42)
            paint.assert_called_once_with(10, island.image, (200, 140))
            self.assertTrue(island.animating)
            self.assertEqual(island.message(10, c.WM_NCHITTEST, 0, 0), c.HTTRANSPARENT)
            iconic.return_value = False  # Restored in the background
            island.refresh(None)
            self.assertFalse(island.animating)
            self.assertIsNone(island.departure)
            show.assert_called_with(10, c.SW_HIDE)

    def test_compact_bar_origin_falls_back_to_brand_center(self):
        self.assertEqual(bar_origin((-200, 100), (272, 116), 0, 0, 1), (-64, 158))

    @unittest.skipUnless(sys.platform == "win32", "Windows fonts")
    def test_drawer_origin_matches_painted_dot_at_each_scale(self):
        for scale in (1, 1.25, 1.5, 2):
            for stretch, direction in ((0, 1), (0.75, 1), (0.75, -1)):
                image = render_bar(scale, 1, True, True, False, 0, True, stretch=stretch, direction=direction)
                x, y = bar_origin((-900, 30), image.size, 1, stretch, direction)
                r, g, b, _ = image.getpixel((x + 900, y - 30))
                self.assertGreater(g, max(r, b))

    def test_shuttle_travels_reverses_and_respects_reduced_motion(self):
        for fps in (60, 144):
            flight = Shuttle()
            outbound = [flight.step(True, 1 / fps, True) for _ in range(fps)]
            self.assertTrue(any(0.1 < y < 0.9 for y in outbound))
            self.assertEqual(outbound[-1], 1)
            inbound = [flight.step(False, 1 / fps, True) for _ in range(fps)]
            self.assertEqual(inbound[-1], 0)
            self.assertFalse(flight.active)
            self.assertEqual(flight.step(True, 0, False), 1)

    def test_dock_moves_above_editor_if_footer_is_too_short(self):
        self.assertEqual(composer_dock(1768, 106, 204, 2), (1672, True))
        self.assertEqual(composer_dock(1768, 40, 204, 2), (1440, False))
        self.assertIsNone(composer_dock(420, 40, 300, 2))

    def test_taskbar_button_respects_both_neighbors_and_dpi(self):
        bar = (0, 2064, 3840, 2160)
        self.assertEqual(slot(bar, 3264, 1342, 2), ((3100, 2084), (152, 56)))
        self.assertEqual(slot(bar, 3264, 3170, 2), ((3196, 2084), (56, 56)))
        self.assertIsNone(slot(bar, 3264, 3200, 2))
        self.assertIsNone(slot((0, 0, 48, 1080), 48, 0, 1))
        self.assertEqual(slot((-1920, 0, 0, 48), -200, -600, 1), ((-282, 10), (76, 28)))

    def test_moving_tail_is_narrower_than_tip_in_both_directions(self):
        center = box(0, HEADER / 2)[1]
        for direction in (-1, 1):
            left = center - contour(150, 0, 1, direction)[1]
            right = contour(150, 0.5, 1, direction)[1] - center
            tip, tail = (right, left) if direction > 0 else (left, right)
            self.assertLess(tail, tip)

    def test_liquid_stretches_both_ways_without_center_overshoot(self):
        for fps in (30, 60, 120, 144, 240):
            motion = LiquidMotion()
            motion.step(0, 0, False)
            for target, direction in [(288, 1), (0, -1)]:
                samples = []
                previous = motion.inset
                for _ in range(fps):
                    inset = motion.slide(target, 1 / fps, True)
                    self.assertGreaterEqual((inset - previous) * direction, 0)
                    previous = inset
                    amount, heading = motion.step(inset / 2, 1 / fps, True)
                    if amount > 0:
                        self.assertEqual(heading, direction)
                    samples.append(amount)
                self.assertGreater(max(samples), 0.75)
                self.assertLess(min(samples), 0)
                self.assertEqual(samples[-1], 0)
                self.assertEqual(motion.inset, target)

    def test_liquid_reversal_and_reduced_motion(self):
        motion = LiquidMotion()
        motion.step(0, 0, False)
        partial = motion.slide(288, 0.1, True)
        self.assertGreater(motion.step(partial / 2, 0.02, True)[0], 0)
        self.assertLess(motion.slide(0, 0.04, True), partial)
        self.assertEqual(motion.slide(288, 0.01, False), 288)
        self.assertEqual(motion.step(144, 0.01, False), (0, 1))
        self.assertEqual(motion.step(144, 0.01, True), (0, 1))

    def test_sidebar_only_offsets_docked_expanded_chat(self):
        chat = Mock(Left=-2400, Right=0, Height=1700)
        nav = Mock(Right=-1824, Width=576)
        body = Mock(Left=-1824, Right=0, Width=1824, Height=1700)
        inset = sidebar_inset(chat, nav, body, 2)
        self.assertEqual(inset, 576)
        x, _ = placement((chat.Left + inset, 0, 0, 1700), (360, 124), 2, (0.5, 0.055))
        self.assertEqual(x + 180, -912)
        body.Right = 80
        self.assertIsNone(sidebar_inset(chat, nav, body, 2))
        body.Right = 0
        # Overlay drawer leaves the body at full width.
        body.Left, body.Width = chat.Left, 2400
        self.assertEqual(sidebar_inset(chat, nav, body, 2), 0)
        # A collapsed icon rail should retain the original window center.
        body.Left = nav.Right = chat.Left + 104
        body.Width = 2296
        self.assertEqual(sidebar_inset(chat, nav, body, 2), 0)

    def test_resize_ignores_stale_and_inconsistent_sidebar_samples(self):
        island = DesktopIsland(Path("."), None, demo=True)
        key = island.layout_target = (42, 7, 2)
        island.accept_sidebar(key, 1, 576)
        island.accept_sidebar(key, 1.32, 576)
        island.layout_since = 2
        island.accept_sidebar(key, 1.9, 0)
        island.accept_sidebar(key, 2.3, None)
        island.accept_sidebar((43, 8, 2), 2.4, 0)
        self.assertEqual(island.sidebar, (key, 576))
        island.accept_sidebar(key, 2.5, 0)
        self.assertEqual(island.sidebar, (key, 0))

    def test_sidebar_expansion_only_starts_one_slide(self):
        island = DesktopIsland(Path("."), None, demo=True)
        key = island.layout_target = (42, 7, 2)
        island.sidebar = (key, 0)
        changes = []
        for index, width in enumerate([0, 238, 354, 354, 495, 566] + [576] * 15):
            before = island.sidebar
            island.accept_sidebar(key, 1 + index * 0.025, width)
            if before != island.sidebar:
                changes.append(island.sidebar[1])
        self.assertEqual(changes, [576])
        island.accept_sidebar(key, 2, 0)
        self.assertEqual(island.sidebar, (key, 0))

    def test_reopening_skips_long_intermediate_plateau(self):
        island = DesktopIsland(Path("."), None, demo=True)
        key = island.layout_target = (42, 7, 2)
        island.accept_sidebar(key, 0, 576)
        island.accept_sidebar(key, 0.32, 576)
        island.accept_sidebar(key, 1, 0)
        # A partial width persists across multiple UIA reads before the
        # actual endpoint arrives. It must never start a separate slide.
        for index in range(10):
            island.accept_sidebar(key, 2 + index * 0.025, 210)
            self.assertEqual(island.sidebar, (key, 0))
        island.accept_sidebar(key, 2.25, 576)
        self.assertEqual(island.sidebar, (key, 576))
        # A genuine change in sidebar size still takes effect.
        island.accept_sidebar(key, 3, 480)
        island.accept_sidebar(key, 3.32, 480)
        self.assertEqual(island.sidebar, (key, 480))

    def test_motion_reverses_and_settles(self):
        opening = approach(0, 1, 0.17, 0.34)
        self.assertAlmostEqual(opening, 0.5)
        self.assertLess(approach(opening, 0, 0.04, 0.3), opening)
        self.assertEqual(approach(opening, 0, 0.5, 0.3), 0)
        self.assertEqual(approach(opening, 1, 0.5, 0.34), 1)

    @unittest.skipUnless(sys.platform == "win32", "Windows foreground tracking")
    def test_preview_follows_client_and_hides_on_switch(self):
        import win32gui as gui
        import win32process

        island = DesktopIsland(Path("."), None, demo=True)
        island.checked = (42, 7)
        island.matches = True
        with (
            patch.object(gui, "GetForegroundWindow", return_value=42) as foreground,
            patch.object(gui, "IsWindowVisible", return_value=True),
            patch.object(gui, "IsIconic", return_value=False) as minimized,
            patch.object(win32process, "GetWindowThreadProcessId", return_value=(3, 7)),
            patch.object(gui, "GetClassName", return_value="OtherWindow"),
            patch.object(gui, "ClientToScreen", return_value=(10, 80)) as position,
            patch.object(gui, "GetClientRect", return_value=(0, 0, 800, 600)) as client,
        ):
            self.assertEqual(island.target()[0], (10, 80, 810, 680))
            position.return_value = (-1600, 0)
            client.return_value = (0, 0, 1600, 900)
            self.assertEqual(island.target()[0], (-1600, 0, 0, 900))
            minimized.return_value = True
            self.assertIsNone(island.target())
            minimized.return_value = False
            foreground.return_value = 43
            self.assertIsNone(island.target())

    def test_positions_and_small_windows(self):
        self.assertEqual(placement((-1000, 100, 0, 700), (360, 124), 2, (0.5, 0.1)), (-680, 136))
        self.assertEqual(placement((0, 0, 600, 500), (360, 124), 2, (1, 1)), (264, 400))
        self.assertIsNone(placement((0, 0, 200, 500), (360, 124), 2, (0.5, 0.1)))

    def test_preferences_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            island = DesktopIsland(Path(tmp), None)
            self.assertFalse(island.enabled)
            island.anchor = (0.7, 0.4)
            island.toggle()
            second = DesktopIsland(Path(tmp), None)
            self.assertEqual(second.anchor, (0.7, 0.4))
            self.assertTrue(second.enabled)

    def test_native_control_only_opens_the_shared_drawer(self):
        with tempfile.TemporaryDirectory() as tmp:
            open_drawer = Mock()
            island = DesktopIsland(Path(tmp), open_drawer)
            island.geometry = ((100, 200), 2)
            island.image = Mock(width=272, height=116)
            island.update(True, "en", {"id": "new"}, 1)
            for key in ("allow_once", "deny", "allow_all"):
                island.action(key)
            open_drawer.assert_not_called()
            island.action("toggle")
            open_drawer.assert_called_once_with(tab="settings", anchor=(124, 224, 348, 292))

            open_drawer.reset_mock()
            island.update(True, "zh-CN", None, 0, connected=False)
            island.action("toggle")
            open_drawer.assert_called_once_with(tab="setup", anchor=(124, 224, 348, 292))
            img = render_bar(1, 1.0, True, True, False, 0, False, needs_pair=True)
            self.assertGreater(img.width, 200)

    def test_cursor_pos_access_denied_keeps_native_island_alive_and_clickable(self):
        import types

        class FakeWinError(Exception):
            pass

        fake_gui = types.ModuleType("win32gui")
        fake_gui.error = FakeWinError
        fake_gui.GetCursorPos = Mock(side_effect=FakeWinError(5, "GetCursorPos", "Access is denied."))
        fake_gui.GetWindowLong = Mock(return_value=8)
        fake_gui.SetWindowPos = Mock()
        fake_gui.SetCapture = Mock()
        fake_gui.GetCapture = Mock(return_value=10)
        fake_gui.ReleaseCapture = Mock()
        fake_gui.DefWindowProc = Mock(return_value=0)

        fake_con = types.ModuleType("win32con")
        fake_con.GWL_EXSTYLE = -20
        fake_con.WS_EX_TOPMOST = 8
        fake_con.HWND_TOPMOST = -1
        fake_con.SWP_NOACTIVATE = 0x0010
        fake_con.SWP_NOSIZE = 0x0001
        fake_con.SWP_SHOWWINDOW = 0x0040
        fake_con.WM_MOUSEACTIVATE = 0x0021
        fake_con.WM_NCHITTEST = 0x0084
        fake_con.WM_CAPTURECHANGED = 0x0215
        fake_con.WM_RBUTTONUP = 0x0205
        fake_con.WM_LBUTTONDOWN = 0x0201
        fake_con.WM_LBUTTONUP = 0x0202
        fake_con.WM_MOUSEMOVE = 0x0200
        fake_con.MK_LBUTTON = 0x0001

        self.assertIsNone(cursor_pos(fake_gui))
        self.assertIsNone(cursor_pos(Mock(GetCursorPos=Mock(side_effect=OSError("Access denied")))))

        with tempfile.TemporaryDirectory() as tmp:
            open_drawer = Mock()
            island = DesktopIsland(Path(tmp), open_drawer)
            island.hwnd = 10
            island.checked = (42, 7)
            island.layout_target = (42, 7, 1)
            island.theme_check = 1e9
            island.motion = False
            self.assertIsNone(island.hit(None))

            with (
                patch.dict(sys.modules, {"win32gui": fake_gui, "win32con": fake_con}),
                patch("gemini_bridge.desktop_island.paint_layer") as paint,
            ):
                island.refresh(((0, 0, 1200, 800), 1))
                self.assertIsNone(island.hover)
                self.assertIsNotNone(island.geometry)
                paint.assert_called_once()

                # Clicking should still work via lParam fallback when GetCursorPos is denied.
                lp = (30 << 16) | 30
                island.message(10, fake_con.WM_LBUTTONDOWN, fake_con.MK_LBUTTON, lp)
                island.message(10, fake_con.WM_LBUTTONUP, 0, lp)
                open_drawer.assert_called_once()
