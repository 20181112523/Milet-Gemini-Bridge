"""Local mailbox. Another chat sharing a connection must never claim a targeted note."""

import secrets
import time
import uuid
from datetime import datetime, timezone

NOTE_TTL = 30 * 60
REPLY_TTL = 24 * 60 * 60


class Problem(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds")


class NoteRouting:
    def migrate_notes(self, db):
        columns = {r["name"] for r in db.execute("PRAGMA table_info(owner_notes)")}
        if "sender" not in columns:
            db.execute("ALTER TABLE owner_notes ADD COLUMN sender TEXT NOT NULL DEFAULT 'owner'")
        if "instance" not in columns:
            db.execute("ALTER TABLE owner_notes ADD COLUMN instance TEXT NOT NULL DEFAULT ''")
            # Open-source installs previously used a private database per service.
            db.execute("UPDATE owner_notes SET instance=coalesce((SELECT CASE WHEN count(*)=1 "
                       "THEN min(instance) END FROM catalogs), ?)", (self.note_instance or "",))
        if "session_token" not in columns:
            db.execute("ALTER TABLE owner_notes ADD COLUMN session_token TEXT")
        if "scope" not in columns:
            db.execute("ALTER TABLE owner_notes ADD COLUMN scope TEXT NOT NULL DEFAULT 'unassigned'")
            db.execute("UPDATE owner_notes SET status='unassigned' WHERE status='queued'")
        db.execute("""CREATE TABLE IF NOT EXISTS note_deliveries(
            note_id TEXT NOT NULL, cid TEXT NOT NULL, recipient TEXT NOT NULL,
            PRIMARY KEY(note_id,cid,recipient))""")
        db.execute("""CREATE TABLE IF NOT EXISTS reply_bindings(
            reply_id TEXT PRIMARY KEY, instance TEXT NOT NULL, cid TEXT NOT NULL,
            session_token TEXT NOT NULL, agent_from TEXT NOT NULL, expires REAL NOT NULL,
            note_id TEXT)""")
        db.execute("CREATE INDEX IF NOT EXISTS reply_expiry ON reply_bindings(expires)")
        db.execute("CREATE INDEX IF NOT EXISTS owner_note_route ON owner_notes(instance,scope,created_at)")

    def _note(self, db, row):
        path = None
        if row["session_token"]:
            chat = self.get_chat_session(db, row["cid"], row["session_token"])
            if chat:
                path = chat["path"]
        return {
            "id": row["id"], "cid": row["cid"], "text": row["text"], "mode": row["mode"],
            "from": row["sender"], "scope": row["scope"], "sessionPath": path,
            "status": row["status"], "createdAt": stamp(row["created_at"]),
            "deliveredAt": stamp(row["delivered_at"]) if row["delivered_at"] is not None else None,
            "deliveredTool": row["delivered_tool"],
        }

    def _insert_note(self, db, text, cid, mode, sender, scope, token=None):
        if not isinstance(text, str) or not text.strip() or not isinstance(cid, str) or not cid.strip():
            raise Problem("invalid_request", self._text("note.text_and_connection_required"))
        if mode not in ("note", "steer"):
            raise Problem("invalid_request", self._text("note.invalid_mode"))
        if not isinstance(sender, str) or not sender.strip() or len(sender) > 64 or not sender.isprintable():
            raise Problem("invalid_request", self._text("note.invalid_sender"))
        if self.note_instance is None:
            raise Problem("unavailable", self._text("note.mailbox_unavailable"))
        return db.execute(
            """INSERT INTO owner_notes(id,instance,cid,text,mode,sender,scope,session_token,status,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING *""",
            (uuid.uuid4().hex[:16], self.note_instance, cid, text, mode, sender.strip(), scope, token,
             "unassigned" if scope == "unassigned" else "queued", time.time()),
        ).fetchone()

    def enqueue_note(self, text, *, cid="*", mode="note", sender="owner", session_path=None, scope=None):
        if scope is None:
            scope = "session" if session_path is not None else "unassigned"
        if scope not in ("session", "global", "unassigned"):
            raise Problem("invalid_request", self._text("note.invalid_scope"))
        if scope == "session":
            if not isinstance(session_path, str) or not session_path or not isinstance(cid, str) or cid == "*":
                raise Problem("invalid_request", self._text("note.session_fields_required"))
        elif session_path is not None:
            raise Problem("invalid_request", self._text("note.chat_path_requires_session"))
        with self.tx() as db:
            token = None
            if scope == "session":
                chat = db.execute(
                    """SELECT token FROM chat_sessions JOIN current_links USING(cid)
                       WHERE instance=? AND cid=? AND chat_path=?""",
                    (self.note_instance, cid, session_path),
                ).fetchone()
                if not chat:
                    raise Problem("not_found", self._text("note.session_not_linked"))
                token = chat["token"]
            row = self._insert_note(db, text, cid, mode, sender, scope, token)
            return self._note(db, row)

    def cancel_note(self, note_id):
        with self.tx() as db:
            row = db.execute(
                """UPDATE owner_notes SET status='cancelled' WHERE id=? AND instance=?
                   AND (status IN ('queued','unassigned') OR (scope='global' AND status='delivered'))
                   RETURNING *""", (note_id, self.note_instance),
            ).fetchone()
            return self._note(db, row) if row else None

    def delete_note(self, note_id):
        if not isinstance(note_id, str) or not note_id.strip():
            return False
        with self.tx() as db:
            db.execute("DELETE FROM note_deliveries WHERE note_id=?", (note_id,))
            row = db.execute(
                "DELETE FROM owner_notes WHERE id=? AND instance=? RETURNING id",
                (note_id, self.note_instance),
            ).fetchone()
            return row is not None

    def list_notes(self, limit=10):
        cutoff = time.time() - NOTE_TTL
        with self.read_tx() as db:
            has_expired = db.execute(
                "SELECT 1 FROM owner_notes WHERE instance=? AND status='queued' AND created_at<? LIMIT 1",
                (self.note_instance, cutoff),
            ).fetchone() is not None
        if has_expired:
            with self.tx() as db:
                db.execute(
                    "UPDATE owner_notes SET status='expired' WHERE instance=? AND status='queued' AND created_at<?",
                    (self.note_instance, cutoff),
                )
        with self.read_tx() as db:
            rows = db.execute("SELECT * FROM owner_notes WHERE instance=? ORDER BY created_at DESC,rowid DESC LIMIT ?",
                              (self.note_instance, limit))
            return [self._note(db, row) for row in rows]

    def _eligible_notes(self, db, cid, now, session_token, *, steer_only=False):
        query = """SELECT n.* FROM owner_notes n WHERE n.instance=? AND n.cid IN ('*',?)
            AND n.created_at>=? AND (
                (n.scope='session' AND n.status='queued' AND n.session_token=?) OR
                (n.scope='global' AND n.status IN ('queued','delivered') AND NOT EXISTS (
                    SELECT 1 FROM note_deliveries d WHERE d.note_id=n.id AND d.cid=? AND d.recipient=?
                )))"""
        query += " AND n.mode='steer' LIMIT 1" if steer_only else " ORDER BY n.created_at,n.rowid"
        return db.execute(query, (self.note_instance, cid, now - NOTE_TTL, session_token, cid, session_token or ""))

    def pending_steer(self, db, cid, now, session_token=None):
        return self._eligible_notes(db, cid, now, session_token, steer_only=True).fetchone() is not None

    def claim_notes(self, db, cid, tool_name, now, session_token=None):
        rows = self._eligible_notes(db, cid, now, session_token).fetchall()
        db.executemany("INSERT INTO note_deliveries(note_id,cid,recipient) VALUES (?,?,?)",
                       ((r["id"], cid, session_token or "") for r in rows if r["scope"] == "global"))
        db.executemany("UPDATE owner_notes SET status='delivered',delivered_at=?,delivered_tool=? WHERE id=?",
                       ((now, tool_name, r["id"]) for r in rows))
        return [{"id": r["id"], "mode": r["mode"], "text": r["text"], "from": r["sender"],
                 "scope": r["scope"], "createdAt": stamp(r["created_at"])} for r in rows]

    def claim_pending_notes(self, cid, tool_name, session_token=None):
        with self.tx() as db:
            return self.claim_notes(db, cid, tool_name, time.time(), session_token)

    def issue_reply(self, cid, token, sender):
        with self.tx() as db:
            session = self.resolve_chat_session(db, cid, token)
            if not session or not self._linked_session(db, session["cid"], token):
                raise Problem("not_found", self._text("note.inactive_chat"))
            now = time.time()
            db.execute("DELETE FROM reply_bindings WHERE expires<?", (now,))
            reply_id = secrets.token_hex(12)
            db.execute("""INSERT INTO reply_bindings(reply_id,instance,cid,session_token,agent_from,expires)
                          VALUES (?,?,?,?,?,?)""", (reply_id, self.note_instance, session["cid"], token, sender, now + REPLY_TTL))
            return reply_id

    def _linked_session(self, db, cid, token):
        return db.execute("""SELECT 1 FROM chat_sessions JOIN current_links USING(cid)
                             WHERE instance=? AND cid=? AND token=?""", (self.note_instance, cid, token)).fetchone()

    def receive_reply(self, reply_id, text, sender="agent"):
        # The CLI always writes an agent report, even when the sender omitted their own name.
        if isinstance(sender, str) and sender.strip().casefold() == "owner":
            sender = "agent"
        with self.tx() as db:
            binding = db.execute("""SELECT * FROM reply_bindings WHERE reply_id=? AND instance=? AND expires>?""",
                                 (reply_id, self.note_instance, time.time())).fetchone()
            if binding and self._linked_session(db, binding["cid"], binding["session_token"]):
                if binding["note_id"]:
                    row = db.execute("SELECT * FROM owner_notes WHERE id=?", (binding["note_id"],)).fetchone()
                    return self._note(db, row)
                row = self._insert_note(db, text, binding["cid"], "note", binding["agent_from"] or sender,
                                        "session", binding["session_token"])
                db.execute("UPDATE reply_bindings SET note_id=? WHERE reply_id=?", (row["id"], reply_id))
            else:
                row = self._insert_note(db, text, "*", "note", sender, "unassigned")
            return self._note(db, row)
