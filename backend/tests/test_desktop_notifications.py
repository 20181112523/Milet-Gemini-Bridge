import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from gemini_bridge.desktop_notifications import Card, NotificationStack, _fit_description, position, requests
from gemini_bridge.desktop_ui import pending_links
from gemini_bridge.owner_auth import OwnerAuth, digest


class NoticesTest(unittest.TestCase):
    def test_cloudflare_suggestion_once_per_outage(self):
        stack = NotificationStack(Mock())
        def refresh(failed):
            stack.snapshot = requests(set(), set(), None, None, True, suggest_tailscale=failed)
            return stack.visible()

        notice, = refresh(True)
        self.assertEqual(notice.tab, "service")
        stack.dismiss(notice)
        self.assertFalse(refresh(True))
        self.assertFalse(refresh(False))
        self.assertEqual(len(refresh(True)), 1)

    def test_url_change_opens_setup_once_per_address(self):
        stack = NotificationStack(Mock())
        stack.snapshot = requests(set(), set(), None, None, True, url_change="first")
        notice, = stack.visible()
        self.assertEqual(notice.tab, "setup")
        self.assertIn("网址", notice.title)
        stack.dismiss(notice)
        self.assertFalse(stack.visible())
        stack.snapshot = requests(set(), set(), None, None, True, url_change="second")
        self.assertEqual(len(stack.visible()), 1)

    def test_recovery_is_replaced_by_url_change(self):
        notice, = requests(set(), set(), None, None, True, recovered="event")
        self.assertIn("恢复", notice.title)
        notice, = requests(set(), set(), None, None, True, recovered="event", url_change="new")
        self.assertIn("更换", notice.title)

    def test_only_first_connection_shows_connected_notice(self):
        names = {"private-id": "浏览器\n一", "another-id": "浏览器二"}
        stack = NotificationStack(Mock())
        stack.snapshot = requests({"pair"}, {"request"}, None, None, True, names)
        pair, approval, name = stack.visible()
        self.assertEqual(name.tab, "")
        self.assertNotIn("private-id", repr(name))
        self.assertEqual(name.description, "浏览器 一")
        self.assertEqual(name.title, "连接成功")
        stack.dismiss(name)
        self.assertEqual(stack.visible(), [pair, approval])
        stack.open_tab.assert_not_called()
        names.pop("private-id")
        stack.snapshot = requests(set(), set(), None, None, False, names)
        (second,) = stack.visible()
        self.assertEqual(second.tab, "")
        self.assertEqual(second.title, "Connected to Gemini")

    def test_session_naming_prompts_are_not_shown(self):
        stack = NotificationStack(Mock())
        stack.snapshot = requests(set(), set(), None, None, True, sessions={21: "Work", 22: "Work"})
        self.assertEqual(stack.visible(), [])

    def test_only_selected_approval_is_attributed(self):
        item = {"id": "one", "source": "家里\u202e电脑", "command": "private"}
        activity = {"status": "pending", "label": "待审批 · 修改一个文件", "detail": "private"}
        (notice,) = requests(set(), {"one", "two"}, item, activity, True)
        self.assertEqual(notice.tab, "approval:one")
        self.assertEqual(notice.description, "此请求来自 家里 电脑")
        self.assertEqual(notice.title, activity["label"])
        self.assertNotIn("private", repr(notice))
        (english,) = requests(set(), {"one", "two"}, item, None, False)
        self.assertIn("This request is from", english.description)
        (stale,) = requests(set(), {"two"}, item, activity, True)
        self.assertNotIn("电脑", stale.description)
        self.assertEqual(stale.tab, "approval:")

    @unittest.skipUnless(sys.platform == "win32", "Windows fonts")
    def test_long_names_preserve_differentiating_suffix(self):
        from PIL import Image, ImageDraw
        from gemini_bridge.island_view import K, _font

        draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        for value in ("此请求来自 " + "家庭" * 150 + " 02", "Work " * 12 + "Tokyo"):
            fitted = _fit_description(draw, value)
            self.assertTrue(fitted.startswith(value[:5]))
            self.assertTrue(fitted.endswith(value[-5:]))
            self.assertLessEqual(draw.textlength(fitted, _font(12, False, True)), 314 * K)

    @unittest.skipUnless(sys.platform == "win32", "Windows notifications")
    def test_name_click_opens_form_but_close_only_dismisses(self):
        import win32con as c

        for point in ((334, 36), (110, 110)):
            stack = NotificationStack(Mock())
            stack.snapshot = requests(set(), set(), None, None, True, {"id": "Gemini"})
            stack.cards["name"] = Card(1, stack.snapshot[0], 0, 1)
            with patch("win32gui.GetCursorPos", return_value=point):
                for msg in (c.WM_LBUTTONDOWN, c.WM_LBUTTONUP):
                    stack.message(1, msg, 0, 0)
            stack.open_tab.assert_not_called()
            self.assertFalse(stack.visible())

    def test_pending_pairing_is_private_current_and_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            origin = "https://test.example.org"
            auth = OwnerAuth(directory / "owner.sqlite3", origin, "test")
            code = "a" * 48
            with auth.tx() as db:
                for key, resource, ttl in (
                    (digest(code), origin + "/mcp", 60),
                    ("old", origin + "/mcp", -2),
                    ("foreign", "https://other.example.org/mcp", 60),
                ):
                    data = json.dumps(["client", {"resource": resource}, False])
                    auth.put(db, "pending", key, "client", ttl, data)
            keys = pending_links(directory, origin)
            self.assertEqual(keys, {digest(code)})
            (notice,) = requests(keys, set(), None, None, True)
            self.assertNotIn(digest(code), repr(notice))
            self.assertNotIn(code, repr(notice))
            self.assertTrue(auth.approve(code))
            self.assertFalse(pending_links(directory, origin))

    def test_open_review_defers_only_approval_notifications(self):
        reviewing = Mock(return_value=True)
        stack = NotificationStack(Mock(), reviewing=reviewing)
        stack.snapshot = requests({"pair"}, {"one"}, {"id": "one"}, None, True)
        self.assertEqual([n.kind for n in stack.visible()], ["pair"])
        stack.snapshot = requests(set(), {"one", "two"}, {"id": "two"}, None, True)
        self.assertFalse(stack.visible())
        stack.snapshot = requests(set(), {"late"}, {"id": "late"}, None, True)
        reviewing.return_value = False
        self.assertEqual([n.tab for n in stack.visible()], ["approval:late"])

    def test_grouped_notices_and_dismissal_until_new_request(self):
        stack = NotificationStack(Mock())
        stack.snapshot = requests({"ticket"}, {"one", "two"}, {"id": "two", "command": "private"}, None, True)
        pair, approval = stack.visible()
        self.assertEqual(pair.tab, "setup")
        self.assertEqual(approval.tab, "approval:two")
        self.assertNotIn("private", repr(approval))
        stack.dismiss(approval)
        self.assertEqual(stack.visible(), [pair])
        stack.snapshot = requests({"ticket"}, {"one"}, None, None, False)
        self.assertEqual(len(stack.visible()), 1)
        stack.snapshot = requests({"ticket"}, {"one", "new"}, None, None, False)
        self.assertEqual(len(stack.visible()), 2)
        stack.snapshot = ()
        self.assertFalse(stack.visible())
        self.assertFalse(stack.dismissed)
        stack.open_tab.assert_not_called()

    def test_work_area_anchor_and_stack(self):
        work = (0, 0, 3840, 2064)
        self.assertEqual(position(work, 2, 0, 0)[0], 3840)
        self.assertEqual(position(work, 2, 0, 1), (3088, 1760))
        self.assertEqual(position(work, 2, 1, 1), (3088, 1488))

    @unittest.skipUnless(sys.platform == "win32", "Windows notifications")
    def test_click_review_and_close_never_decide(self):
        import win32con as c

        stack = NotificationStack(Mock())
        stack.snapshot = requests({"a"}, {"b"}, {"id": "b"}, None, True)
        for i, notice in enumerate(stack.snapshot):
            stack.cards[notice.kind] = Card(i + 1, notice, i, 1)
            with patch("win32gui.GetCursorPos", return_value=(334, 36) if i == 0 else (110, 110)):
                for msg in (c.WM_LBUTTONDOWN, c.WM_LBUTTONUP):
                    stack.message(i + 1, msg, 0, 0)
        stack.open_tab.assert_called_once_with("approval:b", ANY)
        self.assertEqual(stack.open_tab.call_args.args[1].rect, (12, 12, 360, 136))
        self.assertFalse(stack.visible())

    def test_card_hit_none_and_update_survives_cursor_access_denied(self):
        import types

        class FakeWinError(Exception):
            pass

        notice = requests({"a"}, set(), None, None, True)[0]
        card = Card(1, notice, 0, 1)
        self.assertIsNone(card.hit(None))

        fake_gui = types.ModuleType("win32gui")
        fake_gui.error = FakeWinError
        fake_gui.FindWindow = lambda *_: 1
        fake_gui.GetCursorPos = Mock(side_effect=FakeWinError(5, "GetCursorPos", "Access is denied."))
        fake_gui.ShowWindow = Mock()
        fake_gui.SetWindowPos = Mock()

        fake_api = types.ModuleType("win32api")
        fake_api.MonitorFromPoint = lambda *_: 1
        fake_api.GetMonitorInfo = lambda *_: {"Work": (0, 0, 1920, 1040)}

        fake_con = types.ModuleType("win32con")
        fake_con.SW_SHOWNOACTIVATE = 4
        fake_con.SWP_NOSIZE = 1
        fake_con.SWP_NOACTIVATE = 16
        fake_con.SWP_NOZORDER = 4

        stack = NotificationStack(Mock())
        stack.snapshot = (notice,)
        stack.cards[notice.kind] = card
        with (
            patch.dict(sys.modules, {"win32gui": fake_gui, "win32api": fake_api, "win32con": fake_con}),
            patch("gemini_bridge.desktop_notifications.render", return_value=Mock()),
            patch("gemini_bridge.desktop_notifications.paint_layer") as paint,
            patch.object(card.backdrop, "show"),
        ):
            stack.update(0.016, False)
        paint.assert_called_once()
