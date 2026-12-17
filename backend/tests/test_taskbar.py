import sys
import unittest
from unittest.mock import Mock, patch

from gemini_bridge.taskbar import ChipRoll, Peek, TaskbarButton, chip_dot, chip_label, draw_chip, fold, service_issue


class TaskbarTest(unittest.TestCase):
    def test_service_issue_is_safe_and_manual_stop_stays_quiet(self):
        self.assertIsNone(service_issue({"lifecycle": "stopped"}, True))
        issue = service_issue({"lifecycle": "running", "tunnelWarning": "429", "retrySeconds": 305}, True)
        self.assertEqual(issue["clock"], "5:05")
        self.assertEqual(issue["status"], "cooldown")
        issue = service_issue({"lifecycle": "error", "error": "TLS error https://private.example/token"}, True)
        self.assertIn("握手失败", issue["detail"])
        self.assertNotIn("private", str(issue))

    def test_card_gap_on_top_and_bottom_taskbars(self):
        peek = Peek()
        peek.bounds = (-400, 100, -96, 228)
        self.assertTrue(peek.contains((-380, 150), (-300, 240, -220, 268), 1))
        self.assertTrue(peek.contains((-260, 236), (-300, 240, -220, 268), 1))
        self.assertTrue(peek.contains((-260, 90), (-300, 48, -220, 82), 1))
        self.assertFalse(peek.contains((-60, 90), (-300, 48, -220, 82), 1))

    def test_chip_only_exposes_prepared_summary(self):
        activity = dict(label="执行了一条命令", detail="grep /path/to/private/file", project="private")
        self.assertEqual(chip_label(activity, 0, True), activity["label"])
        self.assertEqual(chip_label({"detail": activity["detail"]}, 0, True), "Bridge")
        self.assertEqual(chip_label(activity, 1, True), "等待审批")
        self.assertEqual(chip_label(None, 2, False), "Approval needed")

    @patch("gemini_bridge.taskbar.orbit_duration", side_effect=lambda slow: 5600 if slow else 3400)
    def test_roll_running_and_result_are_one_pass(self, duration):
        roll = ChipRoll()
        call = dict(id="one", status="running", label="正在执行一条命令")
        result = dict(id="one", status="success", label="执行了一条命令")
        roll.update(0, None, 0, True, True, True)
        idle = roll.update(.1, None, 0, True, True, True)
        first = roll.update(.2, call, 0, True, True, True)
        self.assertEqual(first[3:5], ("Bridge", 0))
        self.assertGreater(first[2] - idle[2], idle[2])
        self.assertAlmostEqual(roll.update(.36, call, 0, True, True, True)[4], .5)
        self.assertEqual(roll.update(1, call, 0, True, True, True)[3:5], ("", 1))
        end = roll.update(2, result, 0, True, True, True)
        self.assertEqual((end[0], end[3]), ("Bridge", call["label"]))
        self.assertEqual(roll.update(3, result, 0, True, True, True)[3:5], ("", 1))
        short = roll.update(4, dict(result, id="two"), 0, True, True, True)
        self.assertEqual(short[0], result["label"])
        self.assertEqual(roll.update(4.1, dict(result, id="three"), 0, True, True, False)[3:5], ("", 1))

    @unittest.skipUnless(sys.platform == "win32", "Windows renderer")
    def test_chip_clips_light_and_scrolling_rows_to_capsule(self):
        for progress in (0, .5, 1):
            chip = draw_chip((264, 56), 2, True, True, 0, False, label="正在执行一条命令",
                             phase=270, outgoing="Bridge", progress=progress)
            for corner in ((0, 0), (263, 0), (0, 55), (263, 55)):
                self.assertEqual(chip.getpixel(corner)[3], 0)

    def test_dot_tracks_left_edge_and_compact_mode_at_display_scale(self):
        self.assertEqual(chip_dot((3200, 2084, 3380, 2140), 2), (3228, 2112))
        self.assertEqual(chip_dot((3100, 2084, 3380, 2140), 2), (3128, 2112))
        self.assertEqual(chip_dot((-180, 10, -60, 45), 1.25), (-162.5, 27.5))
        self.assertEqual(chip_dot((10, 10, 30, 30), 1), (20, 20))

    @unittest.skipUnless(sys.platform == "win32", "Windows taskbar")
    def test_genie_tapers_towards_the_button_and_reverses_on_top_taskbar(self):
        from PIL import Image

        card = Image.new("RGBA", (300, 150), "white")
        target = (100, 200)
        for below in (True, False):
            dot = (182, 180 if below else 370)
            self.assertEqual(fold(card, target, dot, 1), (card, target))
            start, pos = fold(card, target, dot, 0)
            self.assertEqual(pos, dot)
            self.assertEqual(start.size, (1, 1))
            partial, (x, y) = fold(card, target, dot, 0.3)
            self.assertLess(partial.height, card.height)
            top, bottom = (
                partial.getchannel("A").crop((0, row, partial.width, row + 1)).getbbox()
                for row in (0, partial.height - 1)
            )
            near, far = (top, bottom) if below else (bottom, top)
            self.assertLess(near[2] - near[0], far[2] - far[0])
            self.assertEqual(x + near[0], dot[0])
            self.assertEqual(y if below else y + partial.height - 1, dot[1])

    @unittest.skipUnless(sys.platform == "win32", "Windows taskbar")
    def test_click_twice_toggles_settings_even_when_pinned(self):
        import win32con as c

        toggle = Mock()
        button = TaskbarButton(Mock(), Mock(), toggle)
        rect = (120, 900, 310, 952)
        with patch("win32gui.GetWindowRect", return_value=rect), patch.object(button.peek, "hide") as hide:
            for pinned in (False, True):
                button.pinned = pinned
                button.peek.snapshot = None if pinned else (Mock(), (10, 15))
                button.message(1, c.WM_LBUTTONUP, 0, 0)
                self.assertTrue(button.wait_for_leave)
                self.assertIs(button.handoff, button.peek.snapshot)
            hide.assert_not_called()
        self.assertEqual(toggle.call_count, 2)
        toggle.assert_called_with(rect)

    @unittest.skipUnless(sys.platform == "win32", "Windows taskbar")
    def test_hover_delay_and_reduced_motion(self):
        import win32con as c

        peek = Peek()
        peek.hwnd = 1
        args = (
            0.016,
            False,
            (500, 952, 600, 980),
            (0, 940, 900, 1000),
            (0, 0, 900, 1000),
            1,
            True,
            (True, 0),
            True,
            None,
        )
        with (
            patch("win32gui.SetWindowPos") as show,
            patch("win32gui.ShowWindow") as hide,
            patch("gemini_bridge.taskbar.paint_layer") as paint,
        ):
            peek.update(True, 0, *args)
            peek.update(True, .5, *args)
            paint.assert_not_called()
            idle = args
            args = (*idle[:-1], {"status": "success", "label": "执行了一条命令"})
            peek.update(True, 1, *args)
            paint.assert_not_called()
            peek.update(True, 1.25, *args)
            self.assertEqual(peek.progress, 1)
            self.assertTrue(show.call_args.args[-1] & c.SWP_NOACTIVATE)
            peek.update(False, 1.26, *args, pointer=(540, 945))
            peek.update(False, 1.60, *args, pointer=(410, 870))
            peek.update(False, 7, *idle, pointer=(410, 870))
            self.assertEqual(peek.progress, 1)
            peek.update(False, 7.1, *idle, pointer=(100, 200))
            hide.assert_not_called()
            peek.update(False, 7.31, *idle, pointer=(100, 200))
            hide.assert_called_once_with(1, c.SW_HIDE)
            self.assertEqual(peek.progress, 0)
