from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from gemini_bridge.desktop_toolbar import ToolbarHost, ToolbarApi, capsule_contains


class ToolbarTest(TestCase):
    def setUp(self):
        self.island = SimpleNamespace(
            visible_client=(42, 3), checked=(42, 3), show_console=Mock()
        )
        self.host = ToolbarHost(self.island, Mock(), Mock())
        self.api = ToolbarApi(self.host)
        self.host.frame = ((100, 150, 520, 37), True)
        self.host.api.dispatch.return_value = dict(
            ok=True,
            data=dict(capabilities=dict(sessionTickets=True), sessionToken="example"),
        )

    def test_ready_callback_defers_style_changes_to_window_thread(self):
        form = Mock()
        self.host.window = SimpleNamespace(native=form)
        with patch.dict(
            "sys.modules", {"System": SimpleNamespace(Action=lambda fn: fn)}
        ):
            self.api.toolbar_ready()
        form.BeginInvoke.assert_called_once_with(self.host.initialize_window)
        form.Handle.ToInt64.assert_not_called()
        self.assertFalse(self.host.ready)
        form.Handle.ToInt64.return_value = 123
        gui = Mock()
        gui.GetWindowLong.return_value = 0
        dll = Mock()
        dll.dwmapi.DwmExtendFrameIntoClientArea.return_value = 0
        with (
            patch.dict(
                "sys.modules",
                {
                    "System.Drawing": Mock(),
                    "System.Windows.Forms": MagicMock(),
                    "win32gui": gui,
                    "win32con": SimpleNamespace(
                        GWL_EXSTYLE=-20,
                        WS_EX_TOOLWINDOW=128,
                        WS_EX_APPWINDOW=262144,
                        WS_EX_LAYERED=0x80000,
                        WS_EX_TRANSPARENT=32,
                        LWA_ALPHA=2,
                    ),
                },
            ),
            patch("ctypes.windll", dll, create=True),
        ):
            form.BeginInvoke.call_args.args[0]()
        gui.SetWindowLong.assert_called_once_with(123, -20, 0x080800A0)
        self.assertTrue(self.host.ready)

    def test_only_the_visible_capsule_accepts_input(self):
        self.host.ready = True
        self.host._send = Mock()
        self.island.taskbar_dot = lambda: (250, 1000)
        self.island.anchor = (0.5, 0.055)
        self.island.rect = (-800, 40, 800, 940)
        self.host.follow(self.island.rect, 2, None, 0, True)
        self.host.follow(self.island.rect, 2, None, 0, True)
        self.host._send.assert_called_once()
        self.api.toolbar_bounds(self.host.serial, 300, 25, 200, 36, 317)
        rect, home = self.host.frame
        self.assertTrue(home)
        self.assertEqual(rect, (-200, 90, 400, 72))
        self.assertEqual(self.island.dot_center, (-166, 126))
        self.assertTrue(capsule_contains(rect, (0, 126)))
        self.assertFalse(capsule_contains(rect, (-199, 91)))
        self.assertFalse(capsule_contains(rect, (0, 500)))
        self.host.hide(True)
        self.assertTrue(self.host._send.call_args.args[1]["depart"])
        self.api.toolbar_bounds(self.host.serial - 1, 300, 25, 200, 36, 317)
        self.assertIsNone(self.host.frame)

    def test_switch_monitor_and_restore_during_minimize_discard_stale_bounds(self):
        self.host.ready = True
        self.host._send = Mock()
        self.island.taskbar_dot = lambda: (-120, -100)
        self.island.anchor = (0.5, 0.055)
        self.island.rect = (200, 50, 1400, 950)
        self.host.follow(self.island.rect, 1.25, (820, True), 800, True)
        self.assertEqual(self.host.viewport, (200, 50, 1200, 900))
        self.api.toolbar_bounds(self.host.serial, 160, 656, 640, 36, 180)
        self.assertEqual(self.host.frame[0], (400, 870, 800, 45))
        self.host.hide(True)
        self.assertEqual(self.host._send.call_args.args[1]["offsetX"], 256)
        previous = self.host.serial
        self.island.rect = (-1600, -100, 0, 900)
        self.host.follow(self.island.rect, 2, None, 0, True)
        self.assertTrue(self.host._send.call_args.args[1]["reset"])
        self.api.toolbar_bounds(previous, 160, 656, 640, 36, 180)
        self.assertIsNone(self.host.frame)
        self.api.toolbar_bounds(self.host.serial, 300, 25, 200, 36, 317)
        self.assertEqual(self.host.frame[0], (-1000, -50, 400, 72))

    def test_toolbar_routes_only_known_tabs_to_one_drawer(self):
        for tab, expected in [
            ("setup", "setup"),
            ("records", "activity"),
            ("settings", "settings"),
            ("notes", "notes"),
            ("approval:123", "approval:123"),
        ]:
            self.api.open_tab(tab)
            self.island.show_console.assert_called_once_with(
                tab=expected, anchor=(100, 150, 620, 187)
            )
            self.island.show_console.reset_mock()
        self.api.open_tab("unknown")
        self.island.show_console.assert_not_called()
        with self.assertRaises(ValueError):
            self.api.dispatch(dict(op="approvals.decide"))

    def test_dashboard_never_inherits_a_different_clients_chat(self):
        self.host.chat = ((42, 3), "/app/chat")
        self.host.api._dispatch.side_effect = lambda request: dict(ok=True, data={})
        request = dict(v=1, op="dashboard.get")
        self.assertEqual(
            self.api.dispatch(request)["data"]["desktopChatPath"], "/app/chat"
        )
        self.island.visible_client = (43, 4)
        self.assertIsNone(self.api.dispatch(request)["data"]["desktopChatPath"])
        self.host.api._dispatch.assert_called_with(request)

    def test_hidden_or_changed_client_never_receives_activation(self):
        with patch("gemini_bridge.desktop_connector.set_connector") as change:
            self.island.checked = (43, 4)
            self.assertFalse(self.api.set_connector("Bridge", True, "cid")["available"])
            self.island.checked = self.island.visible_client
            self.host.frame = None
            self.assertFalse(self.api.set_connector("Bridge", True, "cid")["available"])
            change.assert_not_called()

    def test_home_draft_binds_only_after_matching_sent_turn(self):
        with (
            patch(
                "gemini_bridge.desktop_connector.set_connector",
                return_value=dict(active=True, available=True, chatPath="/app"),
            ),
            patch("gemini_bridge.desktop_connector.fill_ticket") as fill,
            patch("gemini_bridge.desktop_connector.connector_state") as read,
            patch("gemini_bridge.desktop_connector.has_ticket") as sent,
        ):

            def insert(hwnd, name, path, get_text):
                self.assertEqual((hwnd, name, path), (42, "Bridge", "/app"))
                self.assertEqual(get_text(), "会话编号：example\n\n")
                return True

            fill.side_effect = insert
            result = self.api.set_connector("Bridge", True, "cid")
            self.assertTrue(result["ticketFilled"])
            self.assertNotIn("example", repr(result))
            self.assertTrue(
                self.host.api.dispatch.call_args.args[0]["path"].startswith("draft:")
            )
            sent.return_value = False
            read.side_effect = lambda *_: dict(
                active=False, available=True, chatPath="/app/chat"
            )
            self.assertFalse(self.api.connector_state("Bridge", "cid")["sent"])
            self.assertTrue(self.host.api.dispatch.call_args.args[0]["lookupOnly"])
            sent.return_value = True
            self.assertTrue(self.api.connector_state("Bridge", "cid")["sent"])
            self.assertEqual(
                self.host.api.dispatch.call_args.args[0]["draftToken"], "example"
            )
            self.assertEqual(self.host.pending, {})

    def test_failed_input_check_does_not_issue_ticket(self):
        with (
            patch(
                "gemini_bridge.desktop_connector.set_connector",
                return_value=dict(active=True, chatPath="/app/chat"),
            ),
            patch(
                "gemini_bridge.desktop_connector.fill_ticket",
                side_effect=ValueError("Draft changed"),
            ),
        ):
            self.assertEqual(
                self.api.set_connector("Bridge", True, "cid")["ticketError"],
                "Draft changed",
            )
            self.assertEqual(self.host.api.dispatch.call_count, 1)
            self.assertEqual(
                self.host.api.dispatch.call_args.args[0]["op"], "dashboard.get"
            )
