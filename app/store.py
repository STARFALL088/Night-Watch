"""Optional SQLite snapshot store so a restart does not lose a night.

Enabled by setting NW_DB_PATH (for example /data/nightwatch.db in Docker).
Without it the service keeps everything in memory, which is what serverless
hosts without a shared disk want anyway.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path


class SqliteStore:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS sessions ("
            " session_id TEXT PRIMARY KEY,"
            " snapshot TEXT NOT NULL,"
            " updated_at REAL NOT NULL)"
        )
        self._conn.commit()
        self._lock = threading.Lock()

    def save(self, session_id: str, snapshot: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions(session_id, snapshot, updated_at)"
                " VALUES (?, ?, strftime('%s','now'))"
                " ON CONFLICT(session_id) DO UPDATE SET"
                " snapshot = excluded.snapshot, updated_at = excluded.updated_at",
                (session_id, json.dumps(snapshot, ensure_ascii=False)),
            )
            self._conn.commit()

    def load(self, session_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT snapshot FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return json.loads(row[0]) if row else None


def make_store() -> SqliteStore | None:
    path = os.getenv("NW_DB_PATH")
    return SqliteStore(path) if path else None
