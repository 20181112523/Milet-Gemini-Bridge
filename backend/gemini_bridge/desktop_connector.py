"""Gemini's Quill composer, via the desktop island's Windows UI Automation stack.

Only write to an empty composer or replace a lone, verified mention. Never type
text or submit a prompt, read the clipboard or expose the draft. The only key
chords sent are caret navigation (Ctrl+End / Shift+Enter) into the already
foreground-verified Gemini window after a session ticket is filled.
"""

import hashlib
import re
import threading
import time
from urllib.parse import urlsplit

from .control_store import CHAT_PATH

_lock = threading.Lock()
_prepared = {}


def _name(name):
    value = name.strip().removeprefix("@").strip()
    if not value or len(value) > 128 or not value.isprintable() or "@" in value:
        raise ValueError("Invalid Gemini connector name")
    return value


def _mention(name):
    return f"\ufeff{name}\ufeff"


class _Editor:
    def __init__(self, hwnd):
        from .desktop_island import load_automation

        load_automation()
        from System import IntPtr
        from System.Windows.Automation import (
            AutomationElement, ControlType, PropertyCondition, TreeScope, TreeWalker, ValuePattern,
        )

        self.hwnd = hwnd
        root = AutomationElement.FromHandle(IntPtr(hwnd))
        chat = root.FindFirst(
            TreeScope.Descendants, PropertyCondition(AutomationElement.ClassNameProperty, "chat-app")
        )
        if chat is None:
            raise ValueError("Gemini is not ready")
        walker = TreeWalker.RawViewWalker
        node = chat
        for _ in range(10):
            node = walker.GetParent(node)
            if node is None:
                break
            if node.Current.ControlType == ControlType.Document:
                self.document_node = node
                self.document = node.GetCurrentPattern(ValuePattern.Pattern)
                self.path = self.current_path()
                break
        else:
            node = None
        if node is None:
            raise ValueError("Gemini document unavailable")
        edits = PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit)
        for edit in chat.FindAll(TreeScope.Descendants, edits):
            if edit.Current.IsOffscreen or "ql-editor" not in edit.Current.ClassName.split():
                continue
            node = edit
            for _ in range(10):
                node = walker.GetParent(node)
                if node is None or node.Current.ClassName == "chat-app":
                    break
                if "input-area" in node.Current.ClassName.split():
                    self.edit = edit
                    self.pattern = edit.GetCurrentPattern(ValuePattern.Pattern)
                    if not self.pattern.Current.IsReadOnly:
                        return
                    break
        raise ValueError("Gemini composer unavailable")

    def current_path(self):
        url = urlsplit(self.document.Current.Value)
        if url.scheme != "https" or url.hostname != "gemini.google.com":
            raise ValueError("Unexpected Gemini document")
        return url.path

    def read(self):
        return self.pattern.Current.Value

    def blank(self):
        # Quill exposes localized placeholder text as Value even when empty, and
        # clearing via ValuePattern can leave newline-only content without ql-blank.
        return "ql-blank" in self.edit.Current.ClassName.split() or not self.read().strip()

    def check(self, expected):
        import win32gui

        if (win32gui.GetForegroundWindow() != self.hwnd or self.edit.Current.IsOffscreen
                or self.current_path() != self.path or self.read() != expected):
            raise ValueError("Gemini window, conversation or draft changed")

    def write(self, expected, value):
        self.check(expected)
        self.pattern.SetValue(value)


def _state(editor, name):
    return {
        "available": True,
        "active": _mention(name).casefold() in editor.read().casefold(),
        "chatPath": editor.path,
    }


def _move_caret_to_next_line(editor):
    """Place the caret on a fresh line below the filled ticket line."""
    try:
        import ctypes
        import win32gui

        if win32gui.GetForegroundWindow() != editor.hwnd:
            return
        editor.edit.SetFocus()
        user = ctypes.windll.user32
        keys = (
            (0x11, 0),        # Ctrl down
            (0x23, 0),        # End down -> Ctrl+End: jump to document end
            (0x23, 0x0002),   # End up
            (0x11, 0x0002),   # Ctrl up
            (0x10, 0),        # Shift down
            (0x0D, 0),        # Enter down -> Shift+Enter: insert newline, no submit
            (0x0D, 0x0002),   # Enter up
            (0x10, 0x0002),   # Shift up
        )
        for vk, flags in keys:
            user.keybd_event(vk, 0, flags, 0)
    except Exception:
        # Caret placement is best-effort; the filled ticket still has newlines.
        pass


def _bare_ticket(text, name):
    """True when the composer holds only the connector mention and a ticket header."""
    plain = text.replace("\ufeff", "").strip()
    if not plain.casefold().startswith(name.casefold()):
        return False
    rest = plain[len(name):].strip()
    if not rest:
        return True
    return bool(
        re.fullmatch(
            r"会话编号[：:]\s*GB-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}",
            rest,
            re.IGNORECASE,
        )
    )


def connector_state(hwnd, name):
    try:
        with _lock:
            return _state(_Editor(hwnd), _name(name))
    except Exception:
        # Accessibility elements can disappear during a navigation.
        return {"available": False, "active": False, "chatPath": ""}


def chat_path_state(hwnd):
    if not _lock.acquire(timeout=0.4):
        return {"available": False, "chatPath": ""}
    try:
        return {"available": True, "chatPath": _Editor(hwnd).path}
    except Exception:
        return {"available": False, "chatPath": ""}
    finally:
        _lock.release()


def _change(editor, name, active, get_text=None):
    original = editor.read()
    marker = _mention(name).casefold()
    if get_text is None and (marker in original.casefold()) == active:
        return _state(editor, name)
    if active and get_text is None:
        if not editor.blank():
            raise ValueError("Activate the connector before entering a draft")
    elif original.rstrip("\r\n").casefold() != marker and not (get_text is not None and _bare_ticket(original, name)) and (
        active or _prepared.get(editor.hwnd) != (editor.path, hashlib.sha256(original.encode()).digest())
    ):
        raise ValueError("Only a single connector without a draft can be replaced")

    # Gemini resolves @name automatically. A literal query is not activation.
    request = "@" + name if active else ""
    suffix = ""
    if get_text is not None:
        editor.check(original)
        text = get_text()
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Empty session ticket")
        suffix = " " + text
    editor.write(original, request + suffix)
    deadline = time.monotonic() + 1.5
    while True:
        current = editor.read()
        if editor.current_path() != editor.path:
            raise ValueError("Gemini conversation changed")
        if not active and editor.blank():
            _prepared.pop(editor.hwnd, None)
            return _state(editor, name)
        if active and current.casefold().startswith(marker) and current[len(_mention(name)):].strip() == suffix.strip():
            if suffix:
                _prepared[editor.hwnd] = (editor.path, hashlib.sha256(current.encode()).digest())
                _move_caret_to_next_line(editor)
                current = editor.read()
            _prepared[editor.hwnd] = (editor.path, hashlib.sha256(current.encode()).digest())
            return _state(editor, name)
        if time.monotonic() >= deadline:
            # Roll back only the exact unconverted query, never new user input.
            if active and current == request + suffix:
                editor.write(current, request if get_text else "")
            raise ValueError("Gemini could not confirm the connector change")
        time.sleep(0.04)


def set_connector(hwnd, name, active):
    with _lock:
        return _change(_Editor(hwnd), _name(name), active)


def fill_ticket(hwnd, name, path, get_text):
    with _lock:
        editor = _Editor(hwnd)
        if editor.path != path or not (CHAT_PATH.fullmatch(path) or re.fullmatch(r"/(?:u/\d+/)?(?:app/?)?", path)):
            raise ValueError("Open the intended Gemini conversation first")
        _change(editor, _name(name), True, get_text)
        return True


def has_ticket(hwnd, path, token):
    """Bind a home draft only after finding its token in a sent user turn."""
    if not token or not CHAT_PATH.fullmatch(path):
        return False
    try:
        editor = _Editor(hwnd)
        if editor.path != path:
            return False
        from System.Windows.Automation import (
            AutomationElement,
            ControlType,
            PropertyCondition,
            TextPattern,
            TreeScope,
            TreeWalker,
        )

        query_classes = {"user-query", "user-query-container", "user-query-content", "query-text"}
        stop_classes = {"chat-app", "model-response", "input-area", "ql-editor"}

        def in_user_query(node, extra):
            for _ in range(16):
                if node is None:
                    return False
                classes = set((node.Current.ClassName or "").split())
                if classes & (query_classes | extra):
                    return editor.current_path() == path
                if classes & stop_classes:
                    return False
                node = TreeWalker.RawViewWalker.GetParent(node)
            return False

        document = editor.document_node.GetCurrentPattern(TextPattern.Pattern)
        match = document.DocumentRange.FindText(token, False, False)
        if match is not None and in_user_query(match.GetEnclosingElement(), set()):
            return True
        # Newer Gemini pages expose the query bubble as plain Text nodes that the
        # document range may report only after the model response; scan user-query text.
        for text_node in editor.document_node.FindAll(
            TreeScope.Descendants, PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Text)
        ):
            try:
                name = text_node.Current.Name or ""
            except Exception:
                continue
            if token in name and in_user_query(text_node, {"query-text-line", "query-content"}):
                return True
    except Exception:
        # The document can be reconstructed while Gemini streams the answer.
        pass
    return False
