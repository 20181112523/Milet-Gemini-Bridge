"""Cloudflare 引导配置（cloudflare_setup）与本地 config 隧道单元测试。"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from gemini_bridge import cloudflare_setup as cf
from gemini_bridge.cli import start_named_tunnel_process
from gemini_bridge.desktop_ui import sanitize_desktop_prefs

TUNNEL_ID = "11111111-2222-3333-4444-555555555555"
TOKEN = base64.b64encode(
    json.dumps({"a": "acct-123", "t": TUNNEL_ID, "s": "tunnel-secret-xyz"}).encode()
).decode()


class CloudflareSetupTests(unittest.TestCase):
    def test_parse_cert_and_normalize_hostname(self):
        cert = base64.b64encode(
            json.dumps({"accountID": "acc", "zoneID": "zone", "apiToken": "api-token"}).encode()
        ).decode()
        text = f"-----BEGIN ARGO TUNNEL TOKEN-----\n{cert}\n-----END ARGO TUNNEL TOKEN-----\n"
        self.assertEqual(cf.parse_cert(text), {"accountID": "acc", "zoneID": "zone", "apiToken": "api-token"})
        self.assertIsNone(cf.parse_cert("not a cert"))

        self.assertEqual(cf.normalize_hostname("https://Gemini.Example.com/mcp"), "gemini.example.com")
        self.assertEqual(cf.normalize_hostname(" gemini.example.com. "), "gemini.example.com")
        self.assertEqual(cf.normalize_hostname("localhost"), "")
        self.assertEqual(cf.normalize_hostname("bad host"), "")

        with self.assertRaises(cf.CloudflareError) as ctx:
            cf.parse_port("80")
        self.assertEqual(ctx.exception.code, "invalid_port")
        self.assertEqual(cf.parse_port("47645"), 47645)

    def test_apply_new_tunnel_writes_local_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cred = state / "cred.json"
            cred.write_text("{}", encoding="utf-8")
            with (
                patch.object(cf, "_find_exe", return_value="cloudflared"),
                patch.object(cf, "cert_payload", return_value={"accountID": "acct-123", "apiToken": "tok"}),
                patch.object(cf, "create_tunnel", return_value={"id": TUNNEL_ID, "name": "gemini-bridge"}),
                patch.object(cf, "route_dns") as route_mock,
                patch.object(cf, "fetch_token", return_value=TOKEN),
                patch.object(cf, "ensure_credentials", return_value=cred),
            ):
                result = cf.apply(state, {"hostname": "https://gemini.example.com", "port": 47645,
                                          "mode": "new", "tunnelName": "gemini-bridge"})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["origin"], "https://gemini.example.com")
            self.assertEqual(result["tunnelId"], TUNNEL_ID)
            self.assertEqual(result["token"], TOKEN)
            route_mock.assert_called_once_with("gemini-bridge", "gemini.example.com", overwrite=False)
            config_path = Path(result["configPath"])
            self.assertEqual(config_path, state / "cloudflare" / TUNNEL_ID / "config.yml")
            text = config_path.read_text(encoding="utf-8")
            self.assertIn(f"tunnel: {TUNNEL_ID}", text)
            self.assertIn('credentials-file: "' + str(cred).replace("\\", "/") + '"', text)
            self.assertIn("hostname: gemini.example.com", text)
            self.assertIn("service: http://127.0.0.1:47645", text)
            self.assertIn("service: http_status:404", text)
            self.assertEqual(len(result["steps"]), 4)

    def test_apply_dns_exists_returns_tunnel_for_overwrite_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            base_mocks = (
                patch.object(cf, "_find_exe", return_value="cloudflared"),
                patch.object(cf, "cert_payload", return_value={"accountID": "acct-123", "apiToken": "tok"}),
                patch.object(cf, "create_tunnel", return_value={"id": TUNNEL_ID, "name": "gemini-bridge"}),
            )
            with base_mocks[0], base_mocks[1], base_mocks[2], \
                    patch.object(cf, "route_dns", side_effect=cf.CloudflareError("dns_exists", "exists")):
                failed = cf.apply(state, {"hostname": "gemini.example.com", "port": 47645, "mode": "new",
                                          "tunnelName": "gemini-bridge"})
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["code"], "dns_exists")
            self.assertEqual(failed["tunnelId"], TUNNEL_ID)
            self.assertEqual(failed["origin"], "https://gemini.example.com")
            self.assertIn("已创建隧道 gemini-bridge", failed["steps"])

            cred = state / "cred.json"
            cred.write_text("{}", encoding="utf-8")
            with base_mocks[0], base_mocks[1], base_mocks[2], \
                    patch.object(cf, "route_dns") as route_mock, \
                    patch.object(cf, "fetch_token", return_value=TOKEN), \
                    patch.object(cf, "ensure_credentials", return_value=cred):
                ok = cf.apply(state, {"hostname": "gemini.example.com", "port": 47645, "mode": "new",
                                      "tunnelName": "gemini-bridge", "overwriteDns": True})
            self.assertTrue(ok["ok"], ok)
            self.assertTrue(route_mock.call_args.kwargs["overwrite"])

    def test_apply_reuses_same_name_tunnel_and_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cred = state / "cred.json"
            cred.write_text("{}", encoding="utf-8")
            with (
                patch.object(cf, "_find_exe", return_value="cloudflared"),
                patch.object(cf, "cert_payload", return_value={"accountID": "acct-123", "apiToken": "tok"}),
                patch.object(cf, "create_tunnel", side_effect=cf.CloudflareError("tunnel_exists", "exists")),
                patch.object(cf, "list_tunnels", return_value={"ok": True, "tunnels": [
                    {"id": TUNNEL_ID, "name": "gemini-bridge", "connections": 0}]}),
                patch.object(cf, "route_dns"),
                patch.object(cf, "fetch_token", return_value=TOKEN),
                patch.object(cf, "ensure_credentials", return_value=cred),
            ):
                result = cf.apply(state, {"hostname": "gemini.example.com", "port": 47645,
                                          "mode": "new", "tunnelName": "gemini-bridge"})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["tunnelId"], TUNNEL_ID)
            self.assertTrue(any("复用" in item for item in result["warnings"]))

    def test_apply_rejects_bad_input_and_logged_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = cf.apply(Path(tmp), {"hostname": "not a host", "port": 47645})
            self.assertEqual(result["code"], "invalid_hostname")
            with patch.object(cf, "cert_payload", return_value=None):
                result = cf.apply(Path(tmp), {"hostname": "gemini.example.com", "port": 47645})
            self.assertEqual(result["code"], "not_logged_in")

    def test_ensure_credentials_rebuilds_from_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".cloudflared"
            with patch.object(cf, "cloudflared_home", return_value=home):
                cred = cf.ensure_credentials(TUNNEL_ID, TOKEN, "acct-123")
                self.assertEqual(cred, home / f"{TUNNEL_ID}.json")
                data = json.loads(cred.read_text(encoding="utf-8"))
                self.assertEqual(data, {"AccountTag": "acct-123", "TunnelID": TUNNEL_ID, "TunnelSecret": "tunnel-secret-xyz"})
                # 已有凭证文件时不覆盖
                cred.write_text('{"keep": true}', encoding="utf-8")
                self.assertEqual(json.loads(cf.ensure_credentials(TUNNEL_ID, TOKEN).read_text(encoding="utf-8")),
                                 {"keep": True})
            with patch.object(cf, "cloudflared_home", return_value=Path(tmp) / "empty"):
                with self.assertRaises(cf.CloudflareError) as ctx:
                    cf.ensure_credentials(TUNNEL_ID, "not-a-token")
                self.assertEqual(ctx.exception.code, "creds_failed")

    def test_parse_tunnel_list_keeps_zero_deleted_at(self):
        raw = json.dumps([
            {"id": TUNNEL_ID, "name": "milet", "deleted_at": "0001-01-01T00:00:00Z", "connections": [{"id": "c1"}]},
            {"id": "22222222-2222-3333-4444-555555555555", "name": "gone", "deleted_at": "2026-01-02T03:04:05Z"},
        ])
        parsed = cf._parse_tunnel_list("INF noise\n" + raw + "\n")
        self.assertEqual(parsed, [{"id": TUNNEL_ID, "name": "milet", "connections": 1}])

    def test_ensure_config_port_rewrites_service_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cred = state / "cred.json"
            cred.write_text("{}", encoding="utf-8")
            path = cf.write_local_config(state, TUNNEL_ID, cred, "gemini.example.com", 47645)
            self.assertTrue(cf.ensure_config_port(path, 48000))
            text = path.read_text(encoding="utf-8")
            self.assertIn("service: http://127.0.0.1:48000", text)
            self.assertNotIn("47645", text)
            self.assertFalse(cf.ensure_config_port(path, 48000))
            self.assertFalse(cf.ensure_config_port(state / "missing.yml", 48000))

    def test_named_tunnel_runs_local_config_without_token_env(self):
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdout.read1.return_value = b""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = state / "cloudflare" / TUNNEL_ID / "config.yml"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(f"tunnel: {TUNNEL_ID}\n", encoding="utf-8")
            with (
                patch("gemini_bridge.cli._find_cloudflared", return_value="/usr/bin/cloudflared"),
                patch("gemini_bridge.cli._find_external_cloudflared_pids", return_value=[]),
                patch("subprocess.Popen", return_value=fake_proc) as popen_mock,
                patch.dict("os.environ", {"TUNNEL_TOKEN": "leaked-global-token"}, clear=False),
            ):
                origin, proc = start_named_tunnel_process(
                    "", "https://gemini.example.com", 47645,
                    directory=state, config=str(cfg), name="gemini-bridge",
                )
            self.assertEqual(origin, "https://gemini.example.com")
            self.assertIs(proc, fake_proc)
            argv = popen_mock.call_args.args[0]
            env = popen_mock.call_args.kwargs["env"]
            self.assertEqual(argv[argv.index("--config") + 1], str(cfg))
            self.assertEqual(argv[-2:], ["run", "gemini-bridge"])
            self.assertNotIn("TUNNEL_TOKEN", env)

    def test_desktop_prefs_keep_tunnel_config_fields(self):
        prefs = sanitize_desktop_prefs({
            "mode": "tunnel", "origin": "https://gemini.example.com", "tunnelToken": "tok",
            "tunnelConfig": " C:/state/cloudflare/x/config.yml ", "tunnelName": " gemini-bridge ",
            "tunnelProvider": "cloudflare",
        })
        self.assertEqual(prefs["tunnelConfig"], "C:/state/cloudflare/x/config.yml")
        self.assertEqual(prefs["tunnelName"], "gemini-bridge")


if __name__ == "__main__":
    unittest.main()
