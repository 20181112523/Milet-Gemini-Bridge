import unittest
from unittest.mock import Mock, patch

from gemini_bridge import desktop_connector as connector


class FakeEditor:
    hwnd = 42
    path = "/app"
    value = "问问 Gemini\n"

    def read(self):
        return self.value

    def current_path(self):
        return self.path

    def blank(self):
        return self.value == "问问 Gemini\n"

    def check(self, expected):
        if self.value != expected:
            raise ValueError("Draft changed")

    def write(self, expected, value):
        self.check(expected)
        self.value = value.replace("@Gemini Bridge", "\ufeffGemini Bridge\ufeff") or "问问 Gemini\n"


class ConnectorTest(unittest.TestCase):
    def setUp(self):
        self.editor = FakeEditor()
        self.name = "Gemini Bridge"
        self.enterContext(patch.object(connector, "_Editor", return_value=self.editor))
        self.enterContext(patch.dict(connector._prepared, clear=True))

    def test_activation_ticket_and_cancel(self):
        self.assertTrue(connector.set_connector(42, self.name, True)["active"])
        self.assertTrue(connector.fill_ticket(42, self.name, "/app", lambda: "ticket\n\n"))
        self.assertTrue(self.editor.value.endswith(" ticket\n\n"))
        self.assertFalse(connector.set_connector(42, self.name, False)["active"])
        self.assertTrue(self.editor.blank())

    def test_plain_text_is_neither_activation_nor_replaceable(self):
        self.editor.value = "@Gemini Bridge"
        self.assertFalse(connector.connector_state(42, self.name)["active"])
        with self.assertRaises(ValueError):
            connector.set_connector(42, self.name, True)
        self.assertEqual(self.editor.value, "@Gemini Bridge")

    def test_ticket_only_issued_for_correct_chat_and_empty_draft(self):
        issue = Mock()
        connector.set_connector(42, self.name, True)
        with self.assertRaises(ValueError):
            connector.fill_ticket(42, self.name, "/app/other", issue)
        self.editor.value += "draft"
        with self.assertRaises(ValueError):
            connector.fill_ticket(42, self.name, "/app", issue)
        issue.assert_not_called()

    def test_user_edit_after_ticket_blocks_clear(self):
        connector.set_connector(42, self.name, True)
        connector.fill_ticket(42, self.name, "/app", lambda: "ticket")
        self.editor.value += "draft"
        with self.assertRaises(ValueError):
            connector.set_connector(42, self.name, False)
        self.assertTrue(self.editor.value.endswith("draft"))

    def test_changed_draft_during_ticket_request_survives(self):
        def issue():
            self.editor.value = "draft"
            return "ticket"
        connector.set_connector(42, self.name, True)
        with self.assertRaises(ValueError):
            connector.fill_ticket(42, self.name, "/app", issue)
        self.assertEqual(self.editor.value, "draft")

    def test_unresolved_name_rolls_back_only_observed_query(self):
        with patch.object(connector.time, "monotonic", side_effect=[0, 2]), self.assertRaises(ValueError):
            connector.set_connector(42, "Missing", True)
        self.assertTrue(self.editor.blank())

    def test_wrong_document_cannot_bind_ticket(self):
        self.assertFalse(connector.has_ticket(42, "/app/different", "ticket"))
        self.assertFalse(connector.has_ticket(42, "/app", "ticket"))
