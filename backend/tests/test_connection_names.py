import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from gemini_bridge.control_store import Store, pending_connection_names, pending_session_names
from gemini_bridge.native_host import dispatch


class ConnectionNamesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "control.sqlite3"
        self.links = {"a": "Gemini web", "b": "Gemini desktop", "c": "Other"}

    def name(self, cid, name, **extra):
        with patch("gemini_bridge.native_host.health", return_value=("live", {})):
            return dispatch({"v": 1, "op": "connections.name", "cid": cid, "name": name, **extra}, self.directory)

    def pending(self):
        return pending_connection_names(self.directory, "live")

    def test_upgrade_skips_old_connections_only_once(self):
        self.assertEqual(self.pending(), {})
        self.assertFalse(self.path.exists())
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE connections(id TEXT PRIMARY KEY,label TEXT NOT NULL)")
            db.execute("INSERT INTO connections VALUES ('a','Gemini web')")
            db.commit()
        self.assertEqual(self.pending(), {})
        Store(self.path).sync_links("live", self.links)
        self.assertEqual(self.pending(), {"b": "Gemini desktop", "c": "Other"})
        self.assertEqual(self.name("b", "")["data"], {"id": "b", "label": "Gemini desktop"})
        self.assertEqual(self.pending(), {"c": "Other"})
        Store(self.path).sync_links("live", {})
        self.assertEqual(self.pending(), {})
        Store(self.path).sync_links("live", self.links)
        self.assertEqual(self.pending(), {"c": "Other"})

    def test_aliases_affect_display_only(self):
        store = Store(self.path)
        store.sync_links("live", self.links)
        with store.tx() as db:
            aid = store.enqueue(db, "live", "a", "p", "write_file", ["file"], "impact", "", {}, {}, 1)
        self.assertEqual(self.name("a", "  办公室  ")["data"], {"id": "a", "label": "办公室"})
        self.assertTrue(self.name("c", "Gemini impostor")["ok"])
        store = Store(self.path)
        store.sync_links("live", self.links)
        with store.read_tx() as db:
            self.assertEqual(dict(db.execute("SELECT id,label FROM connections")), self.links)
            self.assertTrue(store.is_gemini_sibling(db, "a", "b", instance="live"))
            self.assertFalse(store.is_gemini_sibling(db, "c", "b", instance="live"))
        self.assertEqual(self.pending(), {"b": "Gemini desktop"})
        self.assertIn({"id": "a", "label": "办公室"}, store.dashboard("live")["connections"])
        self.assertEqual(store.approvals()["items"][0]["source"], "办公室")
        self.assertEqual(store.decide(aid, "deny", instance="live")["source"], "办公室")
        for item in store.activity(None)["items"]:
            self.assertEqual(item["source"], "办公室")
            self.assertEqual(item["connectionId"], "a")

    def test_per_chat_names_follow_promoted_ticket_and_preserve_decisions(self):
        store = Store(self.path)
        store.sync_links("live", self.links)
        draft = store.chat_ticket("live", "a", "draft:" + "a" * 36)["sessionToken"]
        self.assertFalse(pending_session_names(self.directory, "live"))
        store.chat_ticket("live", "a", "/app/one", draft)
        other = store.chat_ticket("live", "a", "/app/two")["sessionToken"]
        self.assertEqual(pending_session_names(self.directory, "live"), {1: "Gemini web", 2: "Gemini web"})
        with store.tx() as db:
            for token in (draft, other):
                store.enqueue(db, "live", "a", "p", "write_file", ["a"], "demo", "", {},
                              {"session": {"token": token}}, 1)
        with patch("gemini_bridge.native_host.health", return_value=("live", {})):
            def save(number, name):
                return dispatch({"v": 1, "op": "session.name", "number": number, "name": name}, self.directory)

            self.assertTrue(save(1, "Design")["ok"])
            self.assertEqual(save(2, "design")["error"]["code"], "duplicate_name")
            self.assertFalse(save(True, "Other")["ok"])
            self.assertTrue(save(2, "")["ok"])
            self.assertFalse(pending_session_names(self.directory, "live"))
            self.assertTrue(save(2, "Docs")["ok"])
        store = Store(self.path)
        items = store.approvals()["items"]
        self.assertEqual({i["source"] for i in items}, {"Design · Gemini web", "Docs · Gemini web"})
        self.assertTrue(all(i["status"] == "pending" for i in items))
        self.assertEqual(store.chat_ticket("live", "a", "/app/one")["revision"], 1)
        self.assertEqual(store.decide(items[0]["id"], "deny", instance="live")["source"], items[0]["source"])
        self.assertEqual(store.activity(None)["items"][0]["source"], items[0]["source"])

    def test_reject_invalid_stale_and_duplicate_names(self):
        store = Store(self.path)
        store.sync_links("live", self.links)
        store.sync_links("old", {"d": "Old"})
        for cid in (None, [], "", "d", "bogus"):
            self.assertEqual(self.name(cid, "test")["error"]["code"], "invalid_connection")
        self.assertEqual(self.name("a", "", extra=True)["error"]["code"], "invalid_request")
        for name in (None, 1, [], "  ", "a" * 33, "a\n", "a\0b", "a\u202eb", "\ud800", "a\u2028b"):
            with self.subTest(name=name):
                self.assertEqual(self.name("a", name)["error"]["code"], "invalid_name")
        self.assertEqual(self.pending(), self.links)
        self.assertTrue(self.name("a", "desk")["ok"])
        for name in (" DESK ", "ｄｅｓｋ", "Gemini web", "Other"):
            self.assertEqual(self.name("b", name)["error"]["code"], "duplicate_name")
        self.assertTrue(self.name("b", "中" * 32)["ok"])
        store.sync_links("live", {})
        self.assertEqual(self.name("a", "new")["error"]["code"], "invalid_connection")
