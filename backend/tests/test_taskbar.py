import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gemini_bridge.taskbar import (
    ChipRoll,
    Peek,
    TaskbarButton,
    chip_dot,
    chip_label,
    draw_chip,
    fold,
    service_issue,
    taskbar_reader,
)


class TaskbarTest(unittest.TestCase):
    def test_service_issue_is_safe_and_manual_stop_stays_quiet(self):
        self.assertIsNone(service_issue({"lifecycle": "stopped"}, True))
        issue = service_issue({"lifecycle": "running", "tunnelWarning": "429", "retrySeconds": 305}, True)
        self.assertEqual(issue["clock"], "5:05")
        self.assertEqual(issue["status"], "cooldown")
        issue = service_issue({"lifecycle": "error", "error": "TLS error https://private.example/token"}, True)
        self.assertIn("握手失败", issue["detail"])
        self.assertNotIn("private", str(issue))
        self.assertIsNone(service_issue({"lifecycle": "running", "tunnelWarning": "正在启动 Tailscale Funnel…"}, True))
        self.assertIsNone(service_issue({"lifecycle": "running", "tunnelWarning": "Starting Tailscale Funnel…"}, False))
        self.assertIsNone(service_issue({"lifecycle": "running", "tunnelWarning": "Reconnecting to Cloudflare…"}, False))
        unreachable = service_issue({"lifecycle": "running", "tunnelWarning": "公网隧道无法访问。"}, True)
        self.assertEqual(unreachable["status"], "error")
        self.assertIn("隧道连接异常", unreachable["detail"])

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
        self.assertEqual((end[0], end[3]), (result["label"], call["label"]))
        self.assertEqual(roll.update(5, result, 0, True, True, True)[0], result["label"])
        done = roll.update(7.7, result, 0, True, True, True)
        self.assertEqual((done[0], done[3]), ("Bridge", result["label"]))
        self.assertEqual(roll.update(8.5, result, 0, True, True, True)[3:5], ("", 1))
        short = roll.update(9, dict(result, id="two"), 0, True, True, True)
        self.assertEqual(short[0], result["label"])
        self.assertEqual(roll.update(14.5, dict(result, id="two"), 0, True, True, True)[0], result["label"])
        self.assertEqual(roll.update(14.7, dict(result, id="two"), 0, True, True, True)[0], "Bridge")
        self.assertEqual(roll.update(15, dict(result, id="three"), 0, True, True, False)[3:5], ("", 1))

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

    def test_classic_taskbar_reader_measures_buttons_skips_errors_and_resets_cache(self):
        def make_node(left, right, automation_id="", class_name=""):
            return SimpleNamespace(
                Current=SimpleNamespace(
                    AutomationId=automation_id,
                    ClassName=class_name,
                    BoundingRectangle=SimpleNamespace(Left=left, Right=right),
                )
            )

        bar_hwnd = 100
        tray_hwnd = 200
        rebar_hwnd = 300
        sw_hwnd = 400
        tl_hwnd = 500
        bar_root = object()
        list_nodes = [object(), object(), object()]
        from_handle_calls = []

        def from_handle(ptr):
            from_handle_calls.append(ptr)
            if ptr == bar_hwnd:
                return bar_root
            if ptr == tl_hwnd:
                return list_nodes.pop(0)
            raise AssertionError(f"unexpected handle {ptr}")

        fail_first_child = False
        children = [
            make_node(200, 260),
            make_node(260, 340),
            make_node(float("nan"), float("inf")),
        ]

        class FakeWalker:
            def GetFirstChild(self, node):
                if node is bar_root:
                    return None
                if fail_first_child:
                    raise RuntimeError("transient UIA error")
                return children[0]

            def GetNextSibling(self, node):
                idx = children.index(node)
                return children[idx + 1] if idx + 1 < len(children) else None

        fake_gui = types.ModuleType("win32gui")
        fake_gui.FindWindow = lambda cls, _name: bar_hwnd if cls == "Shell_TrayWnd" else 0
        fake_gui.IsWindowVisible = lambda hwnd: hwnd == bar_hwnd

        def find_window_ex(parent, _after, cls, _name):
            mapping = {
                (bar_hwnd, "TrayNotifyWnd"): tray_hwnd,
                (bar_hwnd, "ReBarWindow32"): rebar_hwnd,
                (bar_hwnd, "Windows.UI.Composition.DesktopWindowContentBridge"): 0,
                (rebar_hwnd, "MSTaskSwWClass"): sw_hwnd,
                (sw_hwnd, "MSTaskListWClass"): tl_hwnd,
            }
            return mapping.get((parent, cls), 0)

        fake_gui.FindWindowEx = find_window_ex
        fake_gui.GetWindowRect = lambda hwnd: {
            bar_hwnd: (0, 1040, 1920, 1080),
            tray_hwnd: (1700, 1040, 1920, 1080),
            rebar_hwnd: (200, 1040, 1700, 1080),
        }[hwnd]

        fake_api = types.ModuleType("win32api")
        fake_api.MonitorFromWindow = lambda _bar, _flag: 1
        fake_api.GetMonitorInfo = lambda _mon: {"Monitor": (0, 0, 1920, 1080)}

        fake_con = types.ModuleType("win32con")
        fake_con.MONITOR_DEFAULTTONEAREST = 2

        fake_winreg = types.ModuleType("winreg")
        fake_winreg.HKEY_CURRENT_USER = 0
        fake_winreg.OpenKey = Mock(side_effect=OSError("no theme key"))

        fake_system = types.ModuleType("System")
        fake_system.IntPtr = lambda value: value
        fake_windows = types.ModuleType("System.Windows")
        fake_automation = types.ModuleType("System.Windows.Automation")
        fake_automation.AutomationElement = SimpleNamespace(FromHandle=from_handle)
        fake_automation.TreeWalker = SimpleNamespace(RawViewWalker=FakeWalker())

        fake_user32 = SimpleNamespace(GetDpiForWindow=lambda _hwnd: 96)
        fake_ctypes = SimpleNamespace(
            c_void_p=lambda value: value,
            windll=SimpleNamespace(user32=fake_user32),
        )

        modules = {
            "win32gui": fake_gui,
            "win32api": fake_api,
            "win32con": fake_con,
            "winreg": fake_winreg,
            "System": fake_system,
            "System.Windows": fake_windows,
            "System.Windows.Automation": fake_automation,
        }
        with (
            patch.dict(sys.modules, modules),
            patch("gemini_bridge.taskbar.load_automation"),
            patch("gemini_bridge.taskbar.ctypes", fake_ctypes),
        ):
            read = taskbar_reader()
            # 1. Classic taskbar measures rightmost button (340), not ReBarWindow32 right (1700).
            result = read()
            self.assertIsNotNone(result)
            self.assertEqual(result[-1], 340)
            self.assertEqual(from_handle_calls.count(tl_hwnd), 1)

            # 2. Transient UIA exception skips the frame (returns None) and clears classic cache.
            fail_first_child = True
            self.assertIsNone(read())
            fail_first_child = False
            recovered = read()
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered[-1], 340)
            self.assertEqual(from_handle_calls.count(tl_hwnd), 2)

            # 3. Taskbar restart (bar hwnd changes) resets cached classic_list even if tl hwnd is reused.
            bar_hwnd = 101
            restarted = read()
            self.assertIsNotNone(restarted)
            self.assertEqual(restarted[-1], 340)
            self.assertEqual(from_handle_calls.count(tl_hwnd), 3)

    def test_taskbar_run_survives_cursor_access_denied(self):
        class FakeWinError(Exception):
            pass

        button = TaskbarButton(Mock(), Mock())
        button.pinned = True
        button.on_outside_press = Mock()

        fake_gui = types.ModuleType("win32gui")
        fake_gui.error = FakeWinError
        fake_gui.WNDCLASS = lambda: SimpleNamespace()
        fake_gui.LoadCursor = lambda *_: 1
        fake_gui.RegisterClass = lambda *_: 1
        fake_gui.CreateWindowEx = lambda *_: 101
        fake_gui.DestroyWindow = Mock()
        fake_gui.UnregisterClass = Mock()
        fake_gui.PumpWaitingMessages = lambda: 0
        fake_gui.GetForegroundWindow = lambda: 0
        fake_gui.IsWindow = lambda hwnd: hwnd == 10
        fake_gui.GetWindowRect = lambda hwnd: (0, 1040, 1920, 1080)
        fake_gui.GetCursorPos = Mock(side_effect=FakeWinError(5, "GetCursorPos", "Access is denied."))
        fake_gui.IsWindowVisible = lambda _hwnd: True
        fake_gui.WindowFromPoint = lambda _pt: 101
        fake_gui.GetAncestor = lambda hwnd, _flag: hwnd
        fake_gui.SetWindowPos = Mock()
        fake_gui.ShowWindow = Mock()

        fake_api = types.ModuleType("win32api")
        fake_api.GetModuleHandle = lambda *_: 1

        fake_con = types.ModuleType("win32con")
        fake_con.IDC_HAND = 32649
        fake_con.WS_EX_LAYERED = 0x80000
        fake_con.WS_EX_TOOLWINDOW = 0x80
        fake_con.WS_EX_TOPMOST = 0x8
        fake_con.WS_POPUP = 0x80000000
        fake_con.SS_NOTIFY = 0x100
        fake_con.VK_LBUTTON = 0x01
        fake_con.HWND_TOPMOST = -1
        fake_con.SWP_NOACTIVATE = 0x10
        fake_con.SWP_NOSIZE = 0x1
        fake_con.SWP_SHOWWINDOW = 0x40
        fake_con.SW_HIDE = 0
        fake_con.QS_ALLINPUT = 0x04FF

        def stop_on_wait(*_):
            button.stopped.set()
            return 0

        fake_user32 = SimpleNamespace(
            SetThreadDpiAwarenessContext=lambda *_: 0,
            SystemParametersInfoW=lambda *_: 1,
            GetAsyncKeyState=lambda *_: 0x8000,
            IsZoomed=lambda *_: 0,
            MsgWaitForMultipleObjects=stop_on_wait,
        )
        fake_dwmapi = SimpleNamespace(DwmFlush=lambda: 1)
        fake_ctypes = SimpleNamespace(
            c_void_p=lambda v: v,
            c_int=lambda v: SimpleNamespace(value=v),
            byref=lambda v: v,
            windll=SimpleNamespace(user32=fake_user32, dwmapi=fake_dwmapi),
        )

        layout = (10, (0, 1040, 1920, 1080), (0, 0, 1920, 1080), ((1600, 1046), (76, 28)), 1.0, True, 400)
        with (
            patch.dict(sys.modules, {"win32gui": fake_gui, "win32api": fake_api, "win32con": fake_con}),
            patch("gemini_bridge.taskbar.ctypes", fake_ctypes),
            patch("gemini_bridge.taskbar.taskbar_reader", return_value=lambda: layout),
            patch("gemini_bridge.taskbar.draw_chip", return_value=Mock()),
            patch("gemini_bridge.taskbar.idle_frame", return_value=Mock()),
            patch("gemini_bridge.taskbar.paint_layer") as paint,
        ):
            button.run()

        paint.assert_called_once()
        button.fallback.assert_not_called()
        button.on_outside_press.assert_not_called()

    def _run_repeater_reader(self, repeater, children, *, tray_left=2247, bar_rect=(0, 1392, 2560, 1440),
                             forbid_child_walk=False):
        bar_hwnd = 100
        tray_hwnd = 200
        bar_root = object()

        class FakeWalker:
            def GetFirstChild(self, node):
                if node is bar_root:
                    return repeater
                if node is repeater:
                    if forbid_child_walk:
                        raise AssertionError("fast path must not walk TaskbarFrameRepeater children")
                    return children[0] if children else None
                return None

            def GetNextSibling(self, node):
                if node is repeater:
                    return None
                idx = children.index(node)
                return children[idx + 1] if idx + 1 < len(children) else None

        fake_gui = types.ModuleType("win32gui")
        fake_gui.FindWindow = lambda cls, _name: bar_hwnd if cls == "Shell_TrayWnd" else 0
        fake_gui.IsWindowVisible = lambda hwnd: hwnd == bar_hwnd
        fake_gui.FindWindowEx = lambda parent, _after, cls, _name: (
            tray_hwnd if (parent, cls) == (bar_hwnd, "TrayNotifyWnd") else 0
        )
        fake_gui.GetWindowRect = lambda hwnd: {
            bar_hwnd: bar_rect,
            tray_hwnd: (tray_left, bar_rect[1], bar_rect[2], bar_rect[3]),
        }[hwnd]

        fake_api = types.ModuleType("win32api")
        fake_api.MonitorFromWindow = lambda _bar, _flag: 1
        fake_api.GetMonitorInfo = lambda _mon: {"Monitor": (0, 0, bar_rect[2], bar_rect[3])}

        fake_con = types.ModuleType("win32con")
        fake_con.MONITOR_DEFAULTTONEAREST = 2

        fake_winreg = types.ModuleType("winreg")
        fake_winreg.HKEY_CURRENT_USER = 0
        fake_winreg.OpenKey = Mock(side_effect=OSError("no theme key"))

        fake_system = types.ModuleType("System")
        fake_system.IntPtr = lambda value: value
        fake_windows = types.ModuleType("System.Windows")
        fake_automation = types.ModuleType("System.Windows.Automation")
        fake_automation.AutomationElement = SimpleNamespace(
            FromHandle=lambda ptr: bar_root if ptr == bar_hwnd else None
        )
        fake_automation.TreeWalker = SimpleNamespace(RawViewWalker=FakeWalker())

        fake_user32 = SimpleNamespace(GetDpiForWindow=lambda _hwnd: 96)
        fake_ctypes = SimpleNamespace(
            c_void_p=lambda value: value,
            windll=SimpleNamespace(user32=fake_user32),
        )

        modules = {
            "win32gui": fake_gui,
            "win32api": fake_api,
            "win32con": fake_con,
            "winreg": fake_winreg,
            "System": fake_system,
            "System.Windows": fake_windows,
            "System.Windows.Automation": fake_automation,
        }
        with (
            patch.dict(sys.modules, modules),
            patch("gemini_bridge.taskbar.load_automation"),
            patch("gemini_bridge.taskbar.ctypes", fake_ctypes),
        ):
            read = taskbar_reader()
            return read()

    def test_win11_26h2_repeater_excludes_system_tray_children(self):
        def make_node(left, right, automation_id="", class_name=""):
            return SimpleNamespace(
                Current=SimpleNamespace(
                    AutomationId=automation_id,
                    ClassName=class_name,
                    BoundingRectangle=SimpleNamespace(Left=left, Right=right),
                )
            )

        repeater = make_node(0, 2552, automation_id="TaskbarFrameRepeater", class_name="ItemsRepeater")
        children = [
            make_node(12, 60, automation_id="StartButton", class_name="ToggleButton"),
            make_node(64, 759, automation_id="Appid: Chrome", class_name="TaskListButtonAutomationPeer"),
            make_node(0, 0, automation_id="HiddenButton", class_name="ToggleButton"),
            make_node(float("nan"), float("inf"), automation_id="BadRect", class_name="ToggleButton"),
            make_node(2100, 2240, automation_id="SystemTrayIcon", class_name="CustomIcon"),
            make_node(2247, 2280, automation_id="SystemTrayIcon", class_name="SystemTray.ChevronIconView"),
            make_node(2280, 2552, automation_id="SystemTrayIcon", class_name="SystemTray.NormalButton"),
            make_node(2247, 2500, automation_id="TrayOverflow", class_name="OtherClass"),
        ]

        result = self._run_repeater_reader(repeater, children, tray_left=2247)
        self.assertIsNotNone(result)
        _bar, _rect, _monitor, placement, _scale, _light, apps = result
        self.assertEqual(apps, 759)
        pos, size = placement
        self.assertGreater(pos[0], 759)
        self.assertLess(pos[0] + size[0], 2247)

        # Non-finite outer BoundingRectangle.Right also falls back to child walk.
        inf_repeater = make_node(0, float("inf"), automation_id="TaskbarFrameRepeater", class_name="ItemsRepeater")
        inf_result = self._run_repeater_reader(inf_repeater, children, tray_left=2247)
        self.assertIsNotNone(inf_result)
        self.assertEqual(inf_result[-1], 759)

        # Repeater containing only SystemTray / invalid children returns None.
        only_tray = [
            make_node(2247, 2552, automation_id="SystemTrayIcon", class_name="SystemTray.NormalButton"),
            make_node(0, 0, automation_id="Empty", class_name="ToggleButton"),
        ]
        self.assertIsNone(self._run_repeater_reader(repeater, only_tray, tray_left=2247))

    def test_repeater_fast_path_skips_child_walk(self):
        repeater = SimpleNamespace(
            Current=SimpleNamespace(
                AutomationId="TaskbarFrameRepeater",
                ClassName="ItemsRepeater",
                BoundingRectangle=SimpleNamespace(Left=0, Right=759),
            )
        )
        result = self._run_repeater_reader(repeater, [], tray_left=2247, forbid_child_walk=True)
        self.assertIsNotNone(result)
        self.assertEqual(result[-1], 759)
