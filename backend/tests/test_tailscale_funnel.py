import io
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from gemini_bridge import cli, desktop_ui, tailscale_funnel as funnel


class FunnelTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stop = threading.Event()
        self.notify = MagicMock()
        self.enterContext(patch.object(funnel, "executable", return_value="tailscale"))

    def start(self):
        return funnel.start(47645, self.stop, self.state, self.notify)

    def test_foreground_auth_and_target(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdout = io.BytesIO(
            b"  https://login.tailscale.com/f/funnel?node=sample\n"
            b"Available on the internet:\n\nhttps://my-pc.example.ts.net/\n"
            b"|-- proxy http://127.0.0.1:47645\nPress Ctrl+C to exit.\n")
        with (
            patch.object(funnel, "_status", side_effect=[{"BackendState": "Running"}, {}]),
            patch.object(funnel.subprocess, "Popen", return_value=proc) as launch,
        ):
            self.assertEqual(self.start(), ("https://my-pc.example.ts.net", proc))
        self.assertEqual(launch.call_args.args[0], ["tailscale", "funnel", "--https=443", "http://127.0.0.1:47645"])
        self.assertIn("https://login.tailscale.com/f/funnel?node=sample",
                      [call.args[1] for call in self.notify.call_args_list])
        self.notify.assert_called_with("", "")

    def test_no_private_or_wrong_target(self):
        for body in (b"Available within your tailnet:\nhttps://pc.example.ts.net/\n|-- proxy http://127.0.0.1:47645",
                     b"Available on the internet:\nhttps://pc.example.ts.net/\n|-- proxy http://127.0.0.1:1234"):
            proc = MagicMock()
            proc.poll.return_value = None
            proc.stdout = io.BytesIO(body)
            with (
                patch.object(funnel, "_status", side_effect=[{"BackendState": "Running"}, {}]),
                patch.object(funnel.subprocess, "Popen", return_value=proc),
                self.assertRaises(ValueError),
            ):
                self.start()
            proc.terminate.assert_called_once()

    def test_wait_for_user_and_cancel(self):
        self.notify.side_effect = lambda *_: self.stop.set()
        with (
            patch.object(funnel, "_status", return_value={"BackendState": "NeedsLogin"}),
            patch.object(funnel.subprocess, "Popen") as launch,
            self.assertRaises(InterruptedError),
        ):
            self.start()
        launch.assert_not_called()
        self.assertIn("Tailscale", self.notify.call_args.args[0])

    def test_missing_install_only_offers_download(self):
        self.notify.side_effect = lambda *_: self.stop.set()
        with (
            patch.object(funnel, "executable", return_value=None),
            patch.object(funnel.subprocess, "Popen") as launch,
            self.assertRaises(InterruptedError),
        ):
            self.start()
        launch.assert_not_called()
        self.assertEqual(self.notify.call_args.args[1], "https://tailscale.com/download")

    def test_cli_selection_and_no_implicit_fallback(self):
        with (
            patch.dict(os.environ, {"GEMINI_BRIDGE_HEADLESS": "1"}),
            patch.object(cli, "state_dir", return_value=self.state),
            patch.object(desktop_ui.ServiceController, "run_managed") as managed,
        ):
            cli.main(["tunnel", "--tunnel-provider", "tailscale"])
            self.assertEqual(managed.call_args.args[0].tunnel_provider, "tailscale")
        self.assertEqual(desktop_ui.load_desktop_prefs(self.state)["tunnelProvider"], "cloudflare")

    def test_cancel_while_waiting_for_authorization(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdout = io.BytesIO(b"https://login.tailscale.com/f/funnel?node=sample\n")
        self.notify.side_effect = lambda _, link: self.stop.set() if link else None
        with (
            patch.object(funnel, "_status", side_effect=[{"BackendState": "Running"}, {}]),
            patch.object(funnel.subprocess, "Popen", return_value=proc),
            self.assertRaises(InterruptedError),
        ):
            self.start()
        proc.terminate.assert_called_once()

    def test_existing_private_serve_untouched(self):
        config = {"Foreground": {"other": {"TCP": {"443": {"HTTPS": True}}}}}
        with (
            patch.object(funnel, "_status", side_effect=[{"BackendState": "Running"}, config]),
            patch.object(funnel.subprocess, "Popen") as launch,
            self.assertRaisesRegex(ValueError, "443"),
        ):
            self.start()
        launch.assert_not_called()

    def test_open_only_official_url_and_keep_it_out_of_webview(self):
        ctrl = desktop_ui.ServiceController(self.state)
        api = desktop_ui.DesktopBridgeApi(self.state, controller=ctrl)
        with patch("webbrowser.open", return_value=True) as browser:
            ctrl._tailscale_link = "https://login.tailscale.com.attacker.example/a/abc"
            self.assertFalse(api.open_tailscale())
            browser.assert_not_called()
            ctrl._tailscale_link = "https://login.tailscale.com/a/abc"
            info = api.get_desktop_info()
            self.assertEqual(info["tailscaleAction"], "authorize")
            self.assertNotIn(ctrl._tailscale_link, str(info))
            self.assertTrue(api.open_tailscale())
            browser.assert_called_once_with(ctrl._tailscale_link)

    def test_provider_persists_and_bypasses_cloudflare(self):
        desktop_ui.QuickTunnelCooldown(self.state).limited(300)
        desktop_ui.save_desktop_prefs(self.state, {"tunnelProvider": "tailscale", "tunnelToken": "unused"})
        ctrl = desktop_ui.ServiceController(self.state, {"noPlugins": True})
        ready = threading.Event()
        proc = MagicMock()
        proc.poll.return_value = None

        def monitor(done, url, port, report):
            report(0)
            ready.set()

        with (
            patch.dict(os.environ, {"GEMINI_BRIDGE_TUNNEL_TOKEN": "unused"}),
            patch.object(cli, "start_quick_tunnel_process") as quick,
            patch.object(cli, "start_named_tunnel_process") as named,
            patch.object(funnel, "start", return_value=("https://pc.example.ts.net", proc)),
            patch.object(desktop_ui, "_monitor_tunnel", side_effect=monitor),
        ):
            try:
                ctrl.start()
                self.assertTrue(ready.wait(12), ctrl.status()["error"])
                self.assertEqual(ctrl.status()["mcpEndpoint"], "https://pc.example.ts.net/mcp")
                self.assertFalse(ctrl.status()["suggestTailscale"])
                self.assertEqual(desktop_ui.native_host.health(self.state)[0], "https://pc.example.ts.net")
                self.assertEqual(desktop_ui.QuickTunnelCooldown(self.state).step, 1)
                quick.assert_not_called()
                named.assert_not_called()
            finally:
                ctrl.stop()
            proc.terminate.assert_called_once()
