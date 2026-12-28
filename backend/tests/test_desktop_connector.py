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


class NewlineBlankEditor(FakeEditor):
    """Clearing via ValuePattern leaves newline-only content without ql-blank."""

    value = "\n\n"

    def blank(self):
        return "ql-blank" in getattr(self, "classes", "") or not self.value.strip()

    def write(self, expected, value):
        self.check(expected)
        self.classes = ""
        if value == "":
            self.value = "\n\n"
        else:
            self.value = value.replace("@Gemini Bridge", "\ufeffGemini Bridge\ufeff")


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

    def test_ticket_refill_allowed_only_when_ticket_only_draft(self):
        connector.set_connector(42, self.name, True)
        connector.fill_ticket(42, self.name, "/app", lambda: "会话编号：GB-ABCD-1234-EF56\n\n")
        with patch.object(connector, "_move_caret_to_next_line") as caret:
            connector.fill_ticket(42, self.name, "/app", lambda: "会话编号：GB-1111-2222-3333\n\n")
            caret.assert_called_once()
        self.assertIn("GB-1111-2222-3333", self.editor.value)
        self.assertNotIn("GB-ABCD-1234-EF56", self.editor.value)

    def test_ticket_refill_blocked_when_user_typed_after_ticket(self):
        connector.set_connector(42, self.name, True)
        connector.fill_ticket(42, self.name, "/app", lambda: "会话编号：GB-ABCD-1234-EF56\n\n")
        self.editor.value += "我有个想法"
        with self.assertRaises(ValueError):
            connector.fill_ticket(42, self.name, "/app", lambda: "会话编号：GB-1111-2222-3333\n\n")
        self.assertTrue(self.editor.value.endswith("我有个想法"))

    def test_newline_from_caret_move_still_allows_deactivation(self):
        def add_line(_editor):
            self.editor.value += "\n"

        with patch.object(connector, "_move_caret_to_next_line", side_effect=add_line):
            connector.set_connector(42, self.name, True)
            connector.fill_ticket(42, self.name, "/app", lambda: "会话编号：GB-ABCD-1234-EF56")
        self.assertTrue(self.editor.value.endswith("GB-ABCD-1234-EF56\n"))
        self.assertEqual(self.editor.value.count("\n"), 1, "凭证下方只应留一行")
        self.assertFalse(connector.set_connector(42, self.name, False)["active"])
        self.assertTrue(self.editor.blank())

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


class QuillClearingTest(unittest.TestCase):
    def setUp(self):
        self.editor = NewlineBlankEditor()
        self.name = "Gemini Bridge"
        self.enterContext(patch.object(connector, "_Editor", return_value=self.editor))
        self.enterContext(patch.dict(connector._prepared, clear=True))

    def test_ticket_adds_one_line_and_clearing_allows_reactivation(self):
        def add_line(_editor):
            self.editor.value += "\n"

        with patch.object(connector, "_move_caret_to_next_line", side_effect=add_line):
            self.assertTrue(connector.set_connector(42, self.name, True)["active"])
            connector.fill_ticket(42, self.name, "/app", lambda: "会话编号：GB-ABCD-1234-EF56")
            self.assertEqual(self.editor.value, "\ufeffGemini Bridge\ufeff 会话编号：GB-ABCD-1234-EF56\n")
            self.assertFalse(connector.set_connector(42, self.name, False)["active"])
            self.assertEqual(self.editor.value, "\n\n")
            self.assertTrue(connector.set_connector(42, self.name, True)["active"])


class EditorBlankTest(unittest.TestCase):
    def editor(self, class_name, value):
        editor = object.__new__(connector._Editor)
        inner = type("Inner", (), {})()
        inner.Current = type("Current", (), {"ClassName": class_name})()
        editor.edit = inner
        editor.read = lambda: value
        return editor

    def test_blank_treats_whitespace_only_value_as_empty(self):
        self.assertTrue(self.editor("ql-editor", "\n\n").blank())
        self.assertTrue(self.editor("ql-editor ql-blank", "问问 Gemini").blank())
        self.assertFalse(self.editor("ql-editor", "草稿").blank())
