import time
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from gemini_bridge.desktop_toolbar import (
    NATIVE_ISLAND_ENV,
    ToolbarHost,
    ToolbarApi,
    capsule_contains,
    dwm_transparency_available,
    rect_contains,
)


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

    def _win32_con(self):
        return SimpleNamespace(
            GWL_EXSTYLE=-20,
            WS_EX_TOOLWINDOW=128,
            WS_EX_APPWINDOW=262144,
            WS_EX_LAYERED=0x80000,
            WS_EX_TRANSPARENT=32,
            LWA_COLORKEY=1,
            LWA_ALPHA=2,
            HWND_TOPMOST=-1,
            SWP_NOACTIVATE=16,
        )

    def test_ready_callback_defers_style_changes_to_window_thread(self):
        form = Mock()
        form.Handle.ToInt64.return_value = 123
        form.webview.Handle.ToInt64.return_value = 456
        form.webview.DefaultBackgroundColor = SimpleNamespace(A=0)
        self.host.window = SimpleNamespace(native=form)
        with patch.dict(
            "sys.modules", {"System": SimpleNamespace(Action=lambda fn: fn)}
        ):
            self.api.toolbar_ready()
        form.BeginInvoke.assert_called_once_with(self.host.initialize_window)
        form.Handle.ToInt64.assert_not_called()
        self.assertFalse(self.host.ready)
        gui = Mock()
        gui.GetWindowLong.return_value = 0
        dll = Mock()
        dll.dwmapi.DwmExtendFrameIntoClientArea.return_value = 0
        dll.gdi32.CreateRectRgn.side_effect = [999, 1000]
        dll.user32.SetWindowRgn.return_value = 1
        drawing = Mock()
        drawing.Color.Transparent = SimpleNamespace(A=0)
        drawing.Color.Black = "black"
        with (
            patch(
                "gemini_bridge.desktop_toolbar.dwm_transparency_available",
                return_value=True,
            ),
            patch.dict(
                "sys.modules",
                {
                    "System.Drawing": drawing,
                    "System.Windows.Forms": MagicMock(),
                    "win32gui": gui,
                    "win32con": self._win32_con(),
                },
            ),
            patch("ctypes.windll", dll, create=True),
        ):
            form.BeginInvoke.call_args.args[0]()
        self.assertEqual(form.BackColor, "black")
        drawing.Color.FromArgb.assert_not_called()
        gui.SetWindowLong.assert_called_once_with(123, -20, 0x080800A0)
        gui.SetLayeredWindowAttributes.assert_called_once_with(123, 0, 255, 2)
        self.assertEqual(dll.gdi32.CreateRectRgn.call_count, 2)
        self.assertEqual(dll.user32.SetWindowRgn.call_count, 2)
        self.assertEqual(self.host.webview_hwnd, 456)
        self.assertEqual(self.host.clip_box, (0, 0, 0, 0))
        self.assertTrue(self.host.ready)
        self.assertFalse(self.host.failed)

    def test_unavailable_dwm_transparency_marks_toolbar_failed_for_native_fallback(self):
        form = Mock()
        self.host.window = SimpleNamespace(native=form)
        gui = Mock()
        with (
            patch(
                "gemini_bridge.desktop_toolbar.dwm_transparency_available",
                return_value=False,
            ),
            patch.dict(
                "sys.modules",
                {
                    "win32gui": gui,
                    "win32con": SimpleNamespace(),
                },
            ),
        ):
            self.host.initialize_window()
        self.assertTrue(self.host.failed)
        self.assertFalse(self.host.ready)
        form.Hide.assert_called_once()
        self.host.wake.set.assert_called_once()
        gui.SetWindowLong.assert_not_called()

    def test_dwm_preflight_fails_closed_when_registry_missing_or_env_forced(self):
        dll = Mock()
        dll.dwmapi.DwmIsCompositionEnabled.return_value = 0
        dll.user32.GetSystemMetrics.return_value = 0
        dll.user32.SystemParametersInfoW.return_value = 0
        fake_winreg = SimpleNamespace(
            HKEY_CURRENT_USER=1,
            OpenKey=Mock(side_effect=OSError("missing key")),
            QueryValueEx=Mock(),
        )
        with (
            patch.dict("os.environ", {}, clear=False),
            patch("ctypes.windll", dll, create=True),
            patch.dict("sys.modules", {"winreg": fake_winreg}),
        ):
            import os

            os.environ.pop(NATIVE_ISLAND_ENV, None)
            self.assertFalse(dwm_transparency_available())

        with patch.dict("os.environ", {NATIVE_ISLAND_ENV: "1"}, clear=False):
            self.assertFalse(dwm_transparency_available())

    def test_opaque_webview_background_or_clip_failure_falls_back_to_native(self):
        form = Mock()
        form.Handle.ToInt64.return_value = 123
        form.webview.Handle.ToInt64.return_value = 456
        self.host.window = SimpleNamespace(native=form)
        gui = Mock()
        gui.GetWindowLong.return_value = 0
        dll = Mock()
        dll.dwmapi.DwmExtendFrameIntoClientArea.return_value = 0
        dll.gdi32.CreateRectRgn.side_effect = [999, 1000]
        dll.user32.SetWindowRgn.return_value = 1
        drawing = Mock()
        drawing.Color.Transparent = SimpleNamespace(A=255)
        drawing.Color.Black = "black"
        with (
            patch(
                "gemini_bridge.desktop_toolbar.dwm_transparency_available",
                return_value=True,
            ),
            patch.dict(
                "sys.modules",
                {
                    "System.Drawing": drawing,
                    "System.Windows.Forms": MagicMock(),
                    "win32gui": gui,
                    "win32con": self._win32_con(),
                },
            ),
            patch("ctypes.windll", dll, create=True),
        ):
            self.host.initialize_window()
        self.assertTrue(self.host.failed)
        self.assertFalse(self.host.ready)
        form.Hide.assert_called_once()

        # Reset and verify SetWindowRgn failure on the child WebView2 triggers fallback too.
        self.host = ToolbarHost(self.island, Mock(), Mock())
        self.host.window = SimpleNamespace(native=form)
        form.Hide.reset_mock()
        gui.GetWindowLong.return_value = 0
        drawing.Color.Transparent = SimpleNamespace(A=0)
        dll.gdi32.CreateRectRgn.side_effect = [999, 1000]
        dll.user32.SetWindowRgn.side_effect = [1, 0]
        with (
            patch(
                "gemini_bridge.desktop_toolbar.dwm_transparency_available",
                return_value=True,
            ),
            patch.dict(
                "sys.modules",
                {
                    "System.Drawing": drawing,
                    "System.Windows.Forms": MagicMock(),
                    "win32gui": gui,
                    "win32con": self._win32_con(),
                },
            ),
            patch("ctypes.windll", dll, create=True),
        ):
            self.host.initialize_window()
        self.assertTrue(self.host.failed)
        self.assertFalse(self.host.ready)
        self.assertIsNone(self.host.scene)
        dll.gdi32.DeleteObject.assert_called_once()
        form.Hide.assert_called_once()

    def test_native_island_preference_skips_toolbar_and_persists(self):
        import tempfile
        from gemini_bridge.desktop_island import DesktopIsland
        from gemini_bridge.settings import read_json, write_json

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_json(
                directory / "island.json",
                {"enabled": True, "anchor": [0.5, 0.055], "nativeIsland": True},
            )
            island = DesktopIsland(directory, Mock())
            self.assertTrue(island.native_island)
            island.anchor = (0.4, 0.08)
            island.save()
            saved = read_json(directory / "island.json", {})
            self.assertTrue(saved["nativeIsland"])
            self.assertEqual(saved["anchor"], [0.4, 0.08])

            form = Mock()
            host = ToolbarHost(island, Mock(), Mock())
            host.window = SimpleNamespace(native=form)
            with patch.dict(
                "sys.modules", {"win32gui": Mock(), "win32con": SimpleNamespace()}
            ):
                host.initialize_window()
            self.assertTrue(host.failed)
            self.assertFalse(host.ready)
            form.Hide.assert_called_once()

    def test_send_rounds_fractional_dpi_viewport_for_set_window_pos(self):
        form = Mock(Visible=True)
        form.webview = Mock()
        self.host.ready = True
        self.host.hwnd = 123
        self.host.window = SimpleNamespace(native=form)
        self.host.pointer_timer = Mock()
        self.host._pointer = Mock()
        self.host._apply_clip = Mock()
        gui = Mock()
        with patch.dict(
            "sys.modules",
            {
                "System": SimpleNamespace(Action=lambda fn: fn),
                "win32gui": gui,
                "win32con": self._win32_con(),
            },
        ):
            self.host._send((-162.5, 27.5, 1363.5, 873.5), {"depart": True})
            form.BeginInvoke.call_args.args[0]()
        gui.SetWindowPos.assert_called_once_with(123, -1, -162, 28, 1364, 874, 16)
        self.assertFalse(self.host.failed)

    def test_send_reapplies_clip_on_show_and_recovers_from_cleared_depart_clip(self):
        form = Mock(Visible=False)
        form.webview = Mock()
        self.host.ready = True
        self.host.hwnd = 123
        self.host.clip_box = None
        self.host.interactive = True
        self.host.window = SimpleNamespace(native=form)
        self.host.pointer_timer = Mock()
        self.host._pointer = Mock()
        gui = Mock()
        gui.GetWindowLong.return_value = 0
        dll = Mock()
        dll.gdi32.CreateRectRgn.return_value = 999
        dll.user32.SetWindowRgn.return_value = 1
        with (
            patch.dict(
                "sys.modules",
                {
                    "System": SimpleNamespace(Action=lambda fn: fn),
                    "win32gui": gui,
                    "win32con": self._win32_con(),
                },
            ),
            patch("ctypes.windll", dll, create=True),
        ):
            self.host._send((0, 0, 1200, 800), {"reset": False})
            form.BeginInvoke.call_args.args[0]()
        self.assertEqual(self.host.clip_box, (0, 0, 0, 0))
        self.assertEqual(dll.user32.SetWindowRgn.call_count, 2)
        self.assertFalse(self.host.interactive)
        gui.SetWindowLong.assert_called_once_with(123, -20, 32)
        form.Show.assert_called_once()
        self.host.pointer_timer.Start.assert_called_once()

    def test_pointer_error_restores_click_through(self):
        self.host.ready = True
        self.host.hwnd = 123
        self.host.interactive = True
        gui = Mock()
        gui.GetCursorPos.side_effect = OSError("Access denied")
        gui.GetWindowLong.return_value = 0
        with patch.dict(
            "sys.modules", {"win32gui": gui, "win32con": self._win32_con()}
        ):
            self.host._pointer()
        self.assertFalse(self.host.interactive)
        gui.SetWindowLong.assert_called_once_with(123, -20, 32)

    def test_native_island_hit_is_safe_before_first_native_frame(self):
        from pathlib import Path
        from gemini_bridge.desktop_island import DesktopIsland

        island = DesktopIsland(Path("."), Mock(), demo=True)
        island.geometry = ((100, 100), 1.25)
        self.assertIsNone(island.hit((120, 120)))

    def test_only_the_visible_capsule_accepts_input(self):
        self.host.ready = True
        self.host._send = Mock()
        self.host.clip_capsule = Mock()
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
        self.host.clip_capsule.assert_called_once_with(
            self.host.serial, (592, 42, 1008, 130)
        )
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
        self.host.clip_capsule = Mock()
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
        with patch(
            "gemini_bridge.desktop_connector.chat_path_state",
            return_value=dict(available=False, chatPath=""),
        ):
            self.assertEqual(
                self.api.dispatch(request)["data"]["desktopChatPath"], "/app/chat"
            )
            self.island.visible_client = (43, 4)
            self.assertIsNone(self.api.dispatch(request)["data"]["desktopChatPath"])
        self.host.api._dispatch.assert_called_with(request)

    def test_dashboard_prefers_fresh_probe_over_stale_toolbar_chat(self):
        self.island.matches = True
        self.island.checked = (42, 3)
        self.host.chat = ((42, 3), "/app/old")
        self.host.api._dispatch.side_effect = lambda request: dict(ok=True, data={})
        with patch(
            "gemini_bridge.desktop_connector.chat_path_state",
            return_value=dict(available=True, chatPath="/app/fresh"),
        ):
            result = self.api.dispatch(dict(v=1, op="dashboard.get"))
        self.assertEqual(result["data"]["desktopChatPath"], "/app/fresh")

    def test_dashboard_drops_stale_toolbar_chat_when_gemini_is_on_home(self):
        self.island.matches = True
        self.island.checked = (42, 3)
        self.host.chat = ((42, 3), "/app/old")
        self.host.api._dispatch.side_effect = lambda request: dict(ok=True, data={})
        with patch(
            "gemini_bridge.desktop_connector.chat_path_state",
            return_value=dict(available=True, chatPath="/app"),
        ):
            result = self.api.dispatch(dict(v=1, op="dashboard.get"))
        self.assertIsNone(result["data"]["desktopChatPath"])

    def test_dashboard_probes_chat_path_when_toolbar_chat_is_missing(self):
        self.host.chat = None
        self.island.visible_client = None
        self.island.matches = True
        self.island.checked = (42, 3)
        self.host.api._dispatch.side_effect = lambda request: dict(ok=True, data={})
        request = dict(v=1, op="dashboard.get")
        with patch(
            "gemini_bridge.desktop_connector.chat_path_state",
            return_value=dict(available=True, chatPath="/app/fresh"),
        ) as read:
            result = self.api.dispatch(request)
            self.assertEqual(result["data"]["desktopChatPath"], "/app/fresh")
            self.assertEqual(self.host.api._dispatch.call_args.args[0]["chatPath"], "/app/fresh")
            self.api.dispatch(request)
            self.assertEqual(read.call_count, 1)
        self.island.visible_client = (43, 4)
        self.assertIsNone(self.api.dispatch(request)["data"]["desktopChatPath"])

    def test_dashboard_probes_last_gemini_client_when_foreground_is_elsewhere(self):
        self.host.chat = None
        self.island.visible_client = None
        self.island.matches = False
        self.island.checked = (9, 9)
        self.island.gemini_client = (42, 3)
        self.host.api._dispatch.side_effect = lambda request: dict(ok=True, data={})
        with patch(
            "gemini_bridge.desktop_connector.chat_path_state",
            return_value=dict(available=True, chatPath="/app/last"),
        ) as read:
            result = self.api.dispatch(dict(v=1, op="dashboard.get"))
        read.assert_called_once_with(42)
        self.assertEqual(result["data"]["desktopChatPath"], "/app/last")

    def test_dashboard_reuses_last_good_probe_when_probe_temporarily_fails(self):
        self.host.chat = None
        self.island.matches = True
        self.island.checked = (42, 3)
        self.host.api._dispatch.side_effect = lambda request: dict(ok=True, data={})
        request = dict(v=1, op="dashboard.get")
        with patch(
            "gemini_bridge.desktop_connector.chat_path_state",
            return_value=dict(available=True, chatPath="/app/fresh"),
        ):
            first = self.api.dispatch(request)
        self.assertEqual(first["data"]["desktopChatPath"], "/app/fresh")
        self.host._path_probe = ((42, 3), "/app/fresh", time.monotonic() - 5)
        with patch(
            "gemini_bridge.desktop_connector.chat_path_state",
            return_value=dict(available=False, chatPath=""),
        ):
            second = self.api.dispatch(request)
        self.assertEqual(second["data"]["desktopChatPath"], "/app/fresh")
        self.host._path_good = ((42, 3), "/app/fresh", time.monotonic() - 30)
        with patch(
            "gemini_bridge.desktop_connector.chat_path_state",
            return_value=dict(available=False, chatPath=""),
        ):
            third = self.api.dispatch(request)
        self.assertIsNone(third["data"]["desktopChatPath"])

    def test_dashboard_includes_pending_workspace_selection(self):
        self.host.chat = ((42, 3), "/app/pending-chat")
        self.host.api._dispatch.side_effect = lambda request: dict(ok=True, data={})
        self.host.api.pending_workspace = Mock(return_value=dict(cid="conn_d", project="beta"))
        result = self.api.dispatch(dict(v=1, op="dashboard.get"))
        self.assertEqual(result["data"]["pendingWorkspace"], dict(cid="conn_d", project="beta"))
        self.host.api.pending_workspace = Mock(return_value=dict(cid="conn_d", project=""))
        result = self.api.dispatch(dict(v=1, op="dashboard.get"))
        self.assertNotIn("pendingWorkspace", result["data"])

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
                self.assertEqual(get_text(), "会话编号：example")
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

    def test_sent_draft_ticket_promotion_conflict_keeps_polling_and_recovers(self):
        self.host.pending["cid"] = "tok"
        self.host.api.dispatch.side_effect = [
            ValueError("conflict"),
            dict(ok=True, data=dict(sessionToken="tok")),
        ]
        with (
            patch(
                "gemini_bridge.desktop_connector.connector_state",
                return_value=dict(active=False, available=True, chatPath="/app/race-chat"),
            ),
            patch("gemini_bridge.desktop_connector.has_ticket", return_value=True),
        ):
            first = self.api.connector_state("Bridge", "cid")
            self.assertFalse(first.get("sent"))
            self.assertEqual(self.host.pending, {"cid": "tok"})
            second = self.api.connector_state("Bridge", "cid")
            self.assertTrue(second.get("sent"))
            self.assertEqual(self.host.pending, {})

    def test_activation_requires_bound_workspace_when_workspaces_exist(self):
        dash = dict(
            capabilities=dict(sessionTickets=True),
            sessionToken="tok",
            projects=[dict(id="alpha"), dict(id="beta")],
            chatSessions=[dict(cid="cid", path="/app/chat", project=None)],
        )
        self.host.api.dispatch.return_value = dict(ok=True, data=dash)
        with (
            patch(
                "gemini_bridge.desktop_connector.set_connector",
                side_effect=lambda *a: dict(active=True, available=True, chatPath="/app/chat"),
            ),
            patch("gemini_bridge.desktop_connector.fill_ticket", return_value=True) as fill,
        ):
            unbound = self.api.set_connector("Bridge", True, "cid")
            self.assertTrue(unbound.get("needsProject"))
            self.assertFalse(unbound.get("projectInvalid"))
            fill.assert_not_called()
            dash["chatSessions"][0]["project"] = "removed"
            invalid = self.api.set_connector("Bridge", True, "cid")
            self.assertTrue(invalid.get("needsProject"))
            self.assertTrue(invalid.get("projectInvalid"))
            fill.assert_not_called()
            dash["chatSessions"][0]["project"] = "alpha"
            bound = self.api.set_connector("Bridge", True, "cid")
            self.assertNotIn("needsProject", bound)
            self.assertTrue(bound.get("ticketFilled"))
            fill.assert_called_once()
            # Explicit normal-chat sentinel (''): allowed without a workspace.
            dash["chatSessions"][0]["project"] = ""
            normal = self.api.set_connector("Bridge", True, "cid")
            self.assertNotIn("needsProject", normal)
            self.assertTrue(normal.get("ticketFilled"))
            self.assertEqual(fill.call_count, 2)

    def test_home_activation_binds_pending_workspace_to_draft_ticket(self):
        calls = []

        def dispatch(request):
            calls.append(dict(request))
            if request["op"] == "dashboard.get":
                return dict(
                    ok=True,
                    data=dict(
                        capabilities=dict(sessionTickets=True),
                        projects=[dict(id="beta"), dict(id="gamma")],
                        chatSessions=[],
                    ),
                )
            if request["op"] == "session.ticket":
                return dict(ok=True, data=dict(sessionToken="tok"))
            return dict(ok=True, data=dict(
                cid=request["cid"], path=request["path"], project=request["project"],
            ))

        self.host.api.dispatch = Mock(side_effect=dispatch)
        self.host.api.pending_workspace = Mock(return_value=dict(cid="cid", project="beta"))

        def insert(hwnd, name, path, get_text):
            self.assertEqual(get_text(), "会话编号：tok")
            return True

        with (
            patch(
                "gemini_bridge.desktop_connector.set_connector",
                side_effect=lambda *a: dict(active=True, available=True, chatPath="/app"),
            ),
            patch("gemini_bridge.desktop_connector.fill_ticket", side_effect=insert),
        ):
            result = self.api.set_connector("Bridge", True, "cid")
        self.assertTrue(result.get("ticketFilled"))
        ticket = next(call for call in calls if call["op"] == "session.ticket")
        bind = next(call for call in calls if call["op"] == "session.project")
        self.assertTrue(ticket["path"].startswith("draft:"))
        self.assertEqual(bind["path"], ticket["path"])
        self.assertEqual(bind["cid"], "cid")
        self.assertEqual(bind["project"], "beta")

    def test_home_activation_requires_pending_workspace_when_workspaces_exist(self):
        dash = dict(
            capabilities=dict(sessionTickets=True),
            sessionToken="tok",
            projects=[dict(id="alpha"), dict(id="beta")],
            chatSessions=[],
        )
        self.host.api.dispatch.return_value = dict(ok=True, data=dash)
        self.host.api.pending_workspace = Mock(return_value=dict(cid="", project=""))
        with (
            patch(
                "gemini_bridge.desktop_connector.set_connector",
                side_effect=lambda *a: dict(active=True, available=True, chatPath="/app"),
            ),
            patch("gemini_bridge.desktop_connector.fill_ticket", return_value=True) as fill,
        ):
            blocked = self.api.set_connector("Bridge", True, "cid")
            self.assertTrue(blocked.get("needsProject"))
            fill.assert_not_called()
            self.host.api.pending_workspace = Mock(return_value=dict(cid="cid", project="beta"))
            allowed = self.api.set_connector("Bridge", True, "cid")
            self.assertNotIn("needsProject", allowed)
            self.assertTrue(allowed.get("ticketFilled"))
            fill.assert_called_once()

    def test_toolbar_bounds_reports_popover_and_widens_clip(self):
        self.host.ready = True
        self.host._send = Mock()
        self.host.clip_capsule = Mock()
        self.host._set_activation = Mock()
        self.host.window = None
        self.island.taskbar_dot = lambda: (250, 1000)
        self.island.anchor = (0.5, 0.055)
        self.island.rect = (-800, 40, 800, 940)
        self.host.follow(self.island.rect, 2, None, 0, False)
        self.host._send.assert_called_once()
        generation = self.host.serial
        self.api.toolbar_bounds(generation, 300, 25, 200, 36, 317, 280, 40, 260, 240)
        rect, home = self.host.frame
        self.assertTrue(home)
        self.assertEqual(rect, (-200, 90, 400, 72))
        self.assertEqual(self.host.popover, (-240, 120, 520, 480))
        self.host._set_activation.assert_called_once_with(True)
        clip_args = self.host.clip_capsule.call_args.args
        self.assertEqual(clip_args[0], generation)
        self.assertEqual(len(clip_args[1]), 2, "胶囊与弹层应合并为双区域裁剪")
        self.assertTrue(rect_contains(self.host.popover, (0, 300)))
        self.assertFalse(rect_contains(self.host.popover, (0, 50)))
        # Closing the popover restores the single capsule clip and non-activating style.
        self.api.toolbar_bounds(generation, 300, 25, 200, 36, 317)
        self.assertIsNone(self.host.popover)
        self.host._set_activation.assert_called_with(False)
        self.assertEqual(len(self.host.clip_capsule.call_args.args[1]), 4)

    def test_toolbar_bounds_ignores_invalid_popover_rect(self):
        self.host.ready = True
        self.host._send = Mock()
        self.host.clip_capsule = Mock()
        self.host._set_activation = Mock()
        self.island.taskbar_dot = lambda: (250, 1000)
        self.island.anchor = (0.5, 0.055)
        self.island.rect = (-800, 40, 800, 940)
        self.host.follow(self.island.rect, 2, None, 0, False)
        generation = self.host.serial
        self.api.toolbar_bounds(generation, 300, 25, 200, 36, 317, 280, 40, 260, 900)
        self.assertIsNone(self.host.popover)
        self.host._set_activation.assert_not_called()
        self.assertEqual(len(self.host.clip_capsule.call_args.args[1]), 4)

    def test_pointer_accepts_popover_area_outside_capsule(self):
        self.host.ready = True
        self.host.hwnd = 123
        self.host.frame = ((0, 0, 200, 36), True)
        self.host.popover = (0, 120, 260, 200)
        gui = Mock()
        gui.GetWindowLong.return_value = 32  # currently click-through
        gui.GetCursorPos.return_value = (100, 200)  # inside popover, outside capsule
        with patch.dict(
            "sys.modules", {"win32gui": gui, "win32con": self._win32_con()}
        ):
            self.host._pointer()
        self.assertTrue(self.host.interactive)
        gui.SetWindowLong.assert_called_once_with(123, -20, 0)
        gui.GetCursorPos.return_value = (100, 80)
        with patch.dict(
            "sys.modules", {"win32gui": gui, "win32con": self._win32_con()}
        ):
            self.host._pointer()
        self.assertFalse(self.host.interactive)
        self.assertEqual(gui.SetWindowLong.call_args.args[2], 32)

    def test_toolbar_bounds_bridges_gap_between_capsule_and_popover(self):
        self.host.ready = True
        self.host._send = Mock()
        self.host.clip_capsule = Mock()
        self.host._set_activation = Mock()
        self.host.window = None
        self.island.taskbar_dot = lambda: (250, 1000)
        self.island.anchor = (0.5, 0.055)
        self.island.rect = (-800, 40, 800, 940)
        self.host.follow(self.island.rect, 2, None, 0, False)
        generation = self.host.serial
        # 胶囊在屏幕 y=90..162，弹层位于其上方并留 4px 缝隙（CSS y=5，高 20）
        self.api.toolbar_bounds(generation, 300, 25, 200, 36, 317, 280, 5, 100, 20)
        self.assertEqual(self.host.popover, (-240, 50, 200, 40))
        zone = self.host.popover_zone
        self.assertEqual(len(zone), 2)
        self.assertEqual(zone[1], (-200, 89, 160, 2), "弹层与胶囊之间的缝隙应补桥接区")
        regions = self.host.clip_capsule.call_args.args[1]
        self.assertEqual(len(regions), 3)
        pop_region, bridge_region = regions[1], regions[2]
        self.assertEqual(len(pop_region), 5, "弹层区域应带独立圆角直径")
        self.assertEqual(pop_region[4], 56, "14px CSS 圆角在 2x 缩放下直径为 56 物理像素")
        self.assertEqual(len(bridge_region), 5)
        # 光标落在胶囊与弹层之间的缝隙时仍视为位于窗口内
        self.host.hwnd = 123
        self.host.frame = ((-200, 90, 400, 72), True)
        gui = Mock()
        gui.GetWindowLong.return_value = 32
        gui.GetCursorPos.return_value = (-120, 89)
        with patch.dict(
            "sys.modules", {"win32gui": gui, "win32con": self._win32_con()}
        ):
            self.host._pointer()
        self.assertTrue(self.host.interactive)

    def test_toolbar_bounds_reports_toast_above_capsule_and_clears_it(self):
        self.host.ready = True
        self.host._send = Mock()
        self.host.clip_capsule = Mock()
        self.host._set_activation = Mock()
        self.host.window = None
        self.island.taskbar_dot = lambda: (250, 1000)
        self.island.anchor = (0.5, 0.055)
        self.island.rect = (-800, 40, 800, 940)
        self.host.follow(self.island.rect, 2, None, 0, False)
        generation = self.host.serial
        self.api.toolbar_bounds(generation, 300, 25, 200, 36, 317, 0, 0, 0, 0, 310, 2, 180, 24)
        self.assertEqual(self.host.toast, (-180, 44, 360, 48))
        regions = self.host.clip_capsule.call_args.args[1]
        self.assertEqual(len(regions), 2)
        self.assertEqual(len(regions[1]), 4, "提示区域是矩形裁剪区")
        # 越界提示不应扩大裁剪区，也不应残留 toast 状态
        self.api.toolbar_bounds(generation, 300, 25, 200, 36, 317, 0, 0, 0, 0, 5000, 2, 180, 24)
        self.assertIsNone(self.host.toast)
        self.assertEqual(len(self.host.clip_capsule.call_args.args[1]), 4)

    def test_dispatch_allows_note_operations(self):
        self.host.api.dispatch.reset_mock()
        self.api.dispatch({"v": 1, "op": "notes.delete", "id": "n1"})
        self.host.api.dispatch.assert_called_once_with({"v": 1, "op": "notes.delete", "id": "n1"})
        self.host.api.dispatch.reset_mock()
        self.api.dispatch({"v": 1, "op": "notes.enqueue", "text": "hi"})
        self.host.api.dispatch.assert_called_once()
        self.host.api.dispatch.reset_mock()
        with self.assertRaises(ValueError):
            self.api.dispatch({"v": 1, "op": "projects.remove", "projectId": "alpha"})
        self.host.api.dispatch.assert_not_called()

    def test_toolbar_api_forwards_pending_workspace(self):
        self.host.api.set_pending_workspace = Mock(
            return_value={"cid": "cid", "project": "beta"}
        )
        self.assertEqual(
            self.api.set_pending_workspace("beta", "cid"),
            {"cid": "cid", "project": "beta"},
        )
        self.host.api.set_pending_workspace.assert_called_once_with("beta", "cid")
        self.host.api.set_pending_workspace = None
        self.assertEqual(
            self.api.set_pending_workspace("beta", "cid"), {"cid": "", "project": ""}
        )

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

    def test_drawer_fit_sets_dwm_signature_and_handles_cursor_pos_error(self):
        import ctypes
        from gemini_bridge.desktop_drawer import DrawerHost

        drawer = DrawerHost(Mock())
        drawer.hwnd = 321
        drawer.owner = "menu"
        drawer.anchor = None
        drawer._on_ui = lambda fn: fn()

        gui = Mock()
        gui.FindWindow.return_value = 0
        gui.GetCursorPos.side_effect = OSError("Access denied")
        api = Mock()
        api.MonitorFromPoint.return_value = 1
        api.GetMonitorInfo.return_value = {"Work": (0, 0, 1920, 1080)}
        con = SimpleNamespace(
            MONITOR_DEFAULTTONEAREST=2, HWND_TOPMOST=-1, SWP_NOACTIVATE=16
        )
        dll = Mock()
        dll.user32.GetDpiForWindow.return_value = 96
        dll.dwmapi.DwmSetWindowAttribute.return_value = 0

        with (
            patch.dict(
                "sys.modules",
                {"win32api": api, "win32con": con, "win32gui": gui},
            ),
            patch("ctypes.windll", dll, create=True),
        ):
            drawer.fit(320)

        self.assertEqual(drawer.anchor, (0, 0, 0, 0))
        gui.SetWindowPos.assert_called_once()
        self.assertEqual(
            dll.dwmapi.DwmSetWindowAttribute.argtypes,
            (ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint),
        )
        self.assertEqual(dll.dwmapi.DwmSetWindowAttribute.restype, ctypes.c_long)
        dll.dwmapi.DwmSetWindowAttribute.assert_called_once()

    def test_initialize_window_disables_system_backdrop_and_detaches_theme_handler(self):
        import ctypes
        from gemini_bridge.desktop_toolbar import (
            DWMWA_SYSTEMBACKDROP_TYPE,
            DWMSBT_NONE,
        )

        class _Event:
            def __init__(self):
                self.removed = []

            def __isub__(self, handler):
                self.removed.append(handler)
                return self

        form = Mock()
        handler = Mock()
        form.on_system_theme_changed = handler
        form.Handle.ToInt64.return_value = 123
        form.webview.Handle.ToInt64.return_value = 456
        form.webview.DefaultBackgroundColor = SimpleNamespace(A=0)
        self.host.window = SimpleNamespace(native=form)

        events = _Event()
        win32_mod = SimpleNamespace(
            SystemEvents=SimpleNamespace(UserPreferenceChanged=events)
        )
        gui = Mock()
        gui.GetWindowLong.return_value = 0
        captured = {}

        def fake_dwm_set(hwnd, attr, value_ptr, size):
            captured["hwnd"] = hwnd.value
            captured["attr"] = attr
            captured["value"] = ctypes.cast(
                value_ptr, ctypes.POINTER(ctypes.c_int)
            ).contents.value
            captured["size"] = size
            return 0

        dll = Mock()
        dll.dwmapi.DwmExtendFrameIntoClientArea.return_value = 0
        dll.dwmapi.DwmSetWindowAttribute.side_effect = fake_dwm_set
        dll.gdi32.CreateRectRgn.side_effect = [999, 1000]
        dll.user32.SetWindowRgn.return_value = 1
        drawing = Mock()
        drawing.Color.Transparent = SimpleNamespace(A=0)
        drawing.Color.Black = "black"

        with (
            patch(
                "gemini_bridge.desktop_toolbar.dwm_transparency_available",
                return_value=True,
            ),
            patch.dict(
                "sys.modules",
                {
                    "Microsoft.Win32": win32_mod,
                    "System.Drawing": drawing,
                    "System.Windows.Forms": MagicMock(),
                    "win32gui": gui,
                    "win32con": self._win32_con(),
                },
            ),
            patch("ctypes.windll", dll, create=True),
        ):
            self.host.initialize_window()

        self.assertTrue(self.host.ready)
        self.assertFalse(self.host.failed)
        self.assertEqual(events.removed, [handler])
        self.assertEqual(
            dll.dwmapi.DwmSetWindowAttribute.argtypes,
            (ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint),
        )
        self.assertEqual(dll.dwmapi.DwmSetWindowAttribute.restype, ctypes.c_long)
        self.assertEqual(captured["hwnd"], 123)
        self.assertEqual(captured["attr"], DWMWA_SYSTEMBACKDROP_TYPE)
        self.assertEqual(captured["value"], DWMSBT_NONE)
        self.assertEqual(captured["size"], ctypes.sizeof(ctypes.c_int))

    def test_disable_system_backdrop_ignores_oserror_and_reapplies_on_show(self):
        from gemini_bridge.desktop_toolbar import _disable_system_backdrop

        dll_err = Mock()
        dll_err.dwmapi.DwmSetWindowAttribute.side_effect = OSError("not supported")
        with patch("ctypes.windll", dll_err, create=True):
            _disable_system_backdrop(123)

        form = Mock(Visible=False)
        form.webview = Mock()
        self.host.ready = True
        self.host.hwnd = 123
        self.host.clip_box = (0, 0, 0, 0)
        self.host.window = SimpleNamespace(native=form)
        self.host.pointer_timer = Mock()
        self.host._pointer = Mock()
        gui = Mock()
        gui.GetWindowLong.return_value = 0
        dll = Mock()
        dll.dwmapi.DwmSetWindowAttribute.return_value = 0
        dll.gdi32.CreateRectRgn.return_value = 999
        dll.user32.SetWindowRgn.return_value = 1
        with (
            patch.dict(
                "sys.modules",
                {
                    "System": SimpleNamespace(Action=lambda fn: fn),
                    "win32gui": gui,
                    "win32con": self._win32_con(),
                },
            ),
            patch("ctypes.windll", dll, create=True),
        ):
            self.host._send((0, 0, 1200, 800), {"reset": False})
            form.BeginInvoke.call_args.args[0]()

        dll.dwmapi.DwmSetWindowAttribute.assert_called_once()
        form.Show.assert_called_once()
