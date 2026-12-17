"""Small durable state store for drafts and one-time record submissions."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


class DraftStore:
    def __init__(self, path: str = "/data/fuelscribe.sqlite3"):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                source_update_id INTEGER UNIQUE
            )""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(drafts)").fetchall()}
            if "source_update_id" not in columns:
                db.execute("ALTER TABLE drafts ADD COLUMN source_update_id INTEGER")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS drafts_source_update ON drafts(source_update_id)")
            db.execute("CREATE INDEX IF NOT EXISTS drafts_sender_status ON drafts(sender_id, status)")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def create(self, draft_id: str, chat_id: int, sender_id: int, kind: str, payload: dict[str, Any], source_update_id: int, ttl: int = 900) -> str:
        now = int(time.time())
        with self.connect() as db:
            db.execute("UPDATE drafts SET status='expired' WHERE status='pending' AND expires_at < ?", (now,))
            db.execute("""INSERT OR IGNORE INTO drafts(id, chat_id, sender_id, kind, status, payload, created_at, expires_at, source_update_id)
                VALUES(?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
                (draft_id, chat_id, sender_id, kind, json.dumps(payload), now, now + ttl, source_update_id))
            row = db.execute("SELECT id FROM drafts WHERE source_update_id=?", (source_update_id,)).fetchone()
            return row["id"] if row else draft_id

    def latest(self, sender_id: int, kind: str = "fuel") -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("""SELECT * FROM drafts WHERE sender_id=? AND kind=? AND status='pending'
                AND expires_at >= ? ORDER BY created_at DESC LIMIT 1""", (sender_id, kind, int(time.time()))).fetchone()
        return self._decode(row) if row else None

    def get(self, draft_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        return self._decode(row) if row else None

    def update_payload(self, draft_id: str, payload: dict[str, Any]) -> bool:
        with self.connect() as db:
            result = db.execute("UPDATE drafts SET payload=? WHERE id=? AND status='pending' AND expires_at>=?",
                (json.dumps(payload), draft_id, int(time.time())))
            return result.rowcount == 1

    def claim(self, draft_id: str, sender_id: int, chat_id: int) -> dict[str, Any] | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT * FROM drafts WHERE id=? AND sender_id=? AND chat_id=?
                AND status='pending' AND expires_at>=?""", (draft_id, sender_id, chat_id, int(time.time()))).fetchone()
            if row is None:
                db.rollback()
                return None
            db.execute("UPDATE drafts SET status='submitting' WHERE id=? AND status='pending'", (draft_id,))
            db.commit()
        return self._decode(row)

    def finish(self, draft_id: str, status: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE drafts SET status=? WHERE id=? AND status='submitting'", (status, draft_id))

    def cancel(self, draft_id: str, sender_id: int, chat_id: int) -> bool:
        with self.connect() as db:
            result = db.execute("UPDATE drafts SET status='cancelled' WHERE id=? AND sender_id=? AND chat_id=? AND status='pending'",
                (draft_id, sender_id, chat_id))
            return result.rowcount == 1

    def receipt_paths(self) -> set[str]:
        """Return receipt paths still needed by live or uncertain fuel drafts."""
        now = int(time.time())
        with self.connect() as db:
            db.execute("UPDATE drafts SET status='expired' WHERE status='pending' AND expires_at < ?", (now,))
            rows = db.execute("SELECT payload FROM drafts WHERE status IN ('pending', 'submitting', 'uncertain')").fetchall()
        paths: set[str] = set()
        for row in rows:
            try:
                path = json.loads(row["payload"]).get("receipt_attachment_path")
            except (json.JSONDecodeError, AttributeError):
                continue
            if isinstance(path, str):
                paths.add(path)
        return paths

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        draft = dict(row)
        draft["payload"] = json.loads(draft["payload"])
        return draft
