"""SQLite persistence for Gemini Bridge Relay users, tokens, and daily quotas."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SLUG_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
SLUG_LEN = 10


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _new_slug() -> str:
    return "".join(secrets.choice(SLUG_ALPHABET) for _ in range(SLUG_LEN))


def _new_token() -> str:
    return "gbr_" + secrets.token_urlsafe(32)


class RelayStore:
    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS users (
                    google_sub TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    slug TEXT NOT NULL UNIQUE,
                    token_hash TEXT NOT NULL UNIQUE,
                    banned INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS daily_usage (
                    slug TEXT NOT NULL,
                    day TEXT NOT NULL,
                    req_count INTEGER NOT NULL DEFAULT 0,
                    bytes_in INTEGER NOT NULL DEFAULT 0,
                    bytes_out INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (slug, day)
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def upsert_google_user(self, google_sub: str, email: str) -> dict:
        """Return existing user (rotating a fresh token on login) or create a new fixed slug."""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT google_sub, email, slug, banned FROM users WHERE google_sub = ?",
                (google_sub,),
            ).fetchone()
            token = _new_token()
            token_hash = _hash_token(token)
            if row is not None:
                if row["banned"]:
                    return {"banned": True, "slug": row["slug"], "email": row["email"]}
                self._conn.execute(
                    "UPDATE users SET email = ?, token_hash = ?, last_seen_at = ? WHERE google_sub = ?",
                    (email, token_hash, now, google_sub),
                )
                self._conn.commit()
                return {
                    "banned": False,
                    "google_sub": google_sub,
                    "email": email,
                    "slug": row["slug"],
                    "token": token,
                    "created": False,
                }
            for _ in range(16):
                slug = _new_slug()
                try:
                    self._conn.execute(
                        """
                        INSERT INTO users (google_sub, email, slug, token_hash, banned, created_at, last_seen_at)
                        VALUES (?, ?, ?, ?, 0, ?, ?)
                        """,
                        (google_sub, email, slug, token_hash, now, now),
                    )
                    self._conn.commit()
                    return {
                        "banned": False,
                        "google_sub": google_sub,
                        "email": email,
                        "slug": slug,
                        "token": token,
                        "created": True,
                    }
                except sqlite3.IntegrityError:
                    continue
            raise RuntimeError("Could not allocate unique relay slug")

    def authenticate_token(self, token: str) -> dict | None:
        if not token or not token.startswith("gbr_"):
            return None
        token_hash = _hash_token(token)
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT google_sub, email, slug, banned FROM users WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE users SET last_seen_at = ? WHERE slug = ?",
                (now, row["slug"]),
            )
            self._conn.commit()
            return dict(row)

    def get_daily_bytes(self, slug: str, day: str | None = None) -> int:
        day = day or _today_utc()
        with self._lock:
            row = self._conn.execute(
                "SELECT bytes_in + bytes_out AS total FROM daily_usage WHERE slug = ? AND day = ?",
                (slug, day),
            ).fetchone()
            return int(row["total"]) if row else 0

    def record_usage(self, slug: str, bytes_in: int = 0, bytes_out: int = 0, requests: int = 0) -> int:
        day = _today_utc()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO daily_usage (slug, day, req_count, bytes_in, bytes_out)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(slug, day) DO UPDATE SET
                    req_count = req_count + excluded.req_count,
                    bytes_in = bytes_in + excluded.bytes_in,
                    bytes_out = bytes_out + excluded.bytes_out
                """,
                (slug, day, requests, max(0, bytes_in), max(0, bytes_out)),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT bytes_in + bytes_out AS total FROM daily_usage WHERE slug = ? AND day = ?",
                (slug, day),
            ).fetchone()
            return int(row["total"]) if row else 0

    def set_banned(self, slug: str, banned: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE users SET banned = ? WHERE slug = ?",
                (1 if banned else 0, slug),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def top_usage(self, day: str | None = None, limit: int = 50) -> list[dict]:
        day = day or _today_utc()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT u.slug, u.email, u.banned, u.last_seen_at,
                       COALESCE(d.req_count, 0) AS req_count,
                       COALESCE(d.bytes_in, 0) AS bytes_in,
                       COALESCE(d.bytes_out, 0) AS bytes_out
                FROM users u
                LEFT JOIN daily_usage d ON d.slug = u.slug AND d.day = ?
                ORDER BY (COALESCE(d.bytes_in, 0) + COALESCE(d.bytes_out, 0)) DESC, u.last_seen_at DESC
                LIMIT ?
                """,
                (day, limit),
            ).fetchall()
            return [dict(r) for r in rows]
