"""Messages this Sprite has accepted. Written to disk before the sender is told "got it", so
one that was being answered when the Sprite stopped is picked up again when it wakes."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

MAX_TRIES = 2


class Inbox:
    def __init__(self, path: Path) -> None:
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS inbox ("
            "id TEXT PRIMARY KEY, message TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, "
            "answer TEXT)"
        )

    def add(self, message: dict[str, Any]) -> bool:
        """False when this message was accepted before."""
        added = self._db.execute(
            "INSERT OR IGNORE INTO inbox (id, message) VALUES (?, ?)",
            (message["message_id"], json.dumps(message)),
        )
        return added.rowcount == 1

    def unanswered(self) -> list[dict[str, Any]]:
        rows = self._db.execute("SELECT message FROM inbox WHERE answer IS NULL ORDER BY rowid")
        return [json.loads(row[0]) for row in rows]

    def start(self, message_id: str) -> bool:
        """Count a try. False once a message has had its tries: it may be what stops us."""
        counted = self._db.execute(
            "UPDATE inbox SET tries = tries + 1 WHERE id = ? AND tries < ?", (message_id, MAX_TRIES)
        )
        return counted.rowcount == 1

    def finish(self, message_id: str, answer: str) -> None:
        # The words and the reply token have done their job; keep only the answer.
        self._db.execute(
            "UPDATE inbox SET answer = ?, message = '{}' WHERE id = ?", (answer, message_id)
        )

    def forget_answers(self) -> None:
        """They are kept only for a sender who asks twice."""
        self._db.execute("UPDATE inbox SET answer = '' WHERE answer IS NOT NULL")

    def answer(self, message_id: str) -> str | None:
        row = self._db.execute("SELECT answer FROM inbox WHERE id = ?", (message_id,)).fetchone()
        return row[0] if row else None

    def close(self) -> None:
        self._db.close()
