from __future__ import annotations

import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Assignment:
    id: int
    token: str
    owner_id: int
    target_input: str
    target_kind: str
    target_phone: str | None
    target_user_id: int | None
    target_tg_username: str | None
    target_display_name: str | None
    nft_username: str
    duration_seconds: int
    status: str
    mode: str
    created_at: str
    accepted_at: str | None
    expires_at: str | None
    reclaimed_at: str | None
    channel_id: int | None
    notes: str | None

    @property
    def expires_dt(self) -> datetime | None:
        if not self.expires_at:
            return None
        return datetime.fromisoformat(self.expires_at)

    @property
    def created_dt(self) -> datetime:
        return datetime.fromisoformat(self.created_at)


class AssignmentStore:
    """Thread-safe SQLite store for username assignments and expiry tracking."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS assignments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token TEXT NOT NULL UNIQUE,
                    owner_id INTEGER NOT NULL,
                    target_input TEXT NOT NULL,
                    target_kind TEXT NOT NULL,
                    target_phone TEXT,
                    target_user_id INTEGER,
                    target_tg_username TEXT,
                    target_display_name TEXT,
                    nft_username TEXT NOT NULL,
                    duration_seconds INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    accepted_at TEXT,
                    expires_at TEXT,
                    reclaimed_at TEXT,
                    channel_id INTEGER,
                    notes TEXT
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assignments_status ON assignments(status);"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assignments_username ON assignments(nft_username);"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _row_to_model(row: sqlite3.Row | None) -> Assignment | None:
        if row is None:
            return None
        return Assignment(**dict(row))

    def create_assignment(
        self,
        *,
        owner_id: int,
        target_input: str,
        target_kind: str,
        target_phone: str | None,
        target_user_id: int | None,
        target_tg_username: str | None,
        target_display_name: str | None,
        nft_username: str,
        duration_seconds: int,
        mode: str,
        channel_id: int | None = None,
        notes: str | None = None,
    ) -> Assignment:
        token = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:12]
        created_at = self._now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO assignments (
                    token, owner_id, target_input, target_kind,
                    target_phone, target_user_id, target_tg_username, target_display_name,
                    nft_username, duration_seconds, status, mode,
                    created_at, channel_id, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_user', ?, ?, ?, ?)
                """,
                (
                    token,
                    owner_id,
                    target_input,
                    target_kind,
                    target_phone,
                    target_user_id,
                    target_tg_username,
                    target_display_name,
                    nft_username.lower().lstrip("@"),
                    duration_seconds,
                    mode,
                    created_at,
                    channel_id,
                    notes,
                ),
            )
            row_id = cur.lastrowid
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE id = ?", (row_id,)
            ).fetchone()
        assert row is not None
        return Assignment(**dict(row))

    def get_by_id(self, assignment_id: int) -> Assignment | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
        return self._row_to_model(row)

    def get_by_token(self, token: str) -> Assignment | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE token = ?", (token,)
            ).fetchone()
        return self._row_to_model(row)

    def get_open_for_username(self, nft_username: str) -> Assignment | None:
        normalized = nft_username.lower().lstrip("@")
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM assignments
                WHERE nft_username = ?
                  AND status IN ('pending_user', 'active')
                ORDER BY id DESC LIMIT 1
                """,
                (normalized,),
            ).fetchone()
        return self._row_to_model(row)

    def list_assignments(
        self, *, statuses: tuple[str, ...] | None = None, limit: int = 30
    ) -> list[Assignment]:
        with self._lock:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM assignments
                    WHERE status IN ({placeholders})
                    ORDER BY id DESC LIMIT ?
                    """,
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM assignments ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [Assignment(**dict(r)) for r in rows]

    def mark_active(
        self,
        assignment_id: int,
        *,
        user_id: int | None = None,
        tg_username: str | None = None,
        display_name: str | None = None,
        notes: str | None = None,
    ) -> Assignment | None:
        now = datetime.now(timezone.utc)
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
            if existing is None:
                return None
            expires = now + timedelta(seconds=int(existing["duration_seconds"]))
            self._conn.execute(
                """
                UPDATE assignments
                SET status = 'active',
                    accepted_at = ?,
                    expires_at = ?,
                    target_user_id = COALESCE(?, target_user_id),
                    target_tg_username = COALESCE(?, target_tg_username),
                    target_display_name = COALESCE(?, target_display_name),
                    notes = COALESCE(?, notes)
                WHERE id = ?
                """,
                (
                    now.isoformat(),
                    expires.isoformat(),
                    user_id,
                    tg_username,
                    display_name,
                    notes,
                    assignment_id,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
        return self._row_to_model(row)

    def extend_expiry(self, assignment_id: int, extra_seconds: int) -> Assignment | None:
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
            if existing is None or existing["status"] != "active" or not existing["expires_at"]:
                return None
            base = datetime.fromisoformat(existing["expires_at"])
            new_expiry = base + timedelta(seconds=extra_seconds)
            new_duration = int(existing["duration_seconds"]) + extra_seconds
            self._conn.execute(
                """
                UPDATE assignments
                SET expires_at = ?, duration_seconds = ?
                WHERE id = ?
                """,
                (new_expiry.isoformat(), new_duration, assignment_id),
            )
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
        return self._row_to_model(row)

    def update_status(
        self,
        assignment_id: int,
        status: str,
        *,
        reclaimed: bool = False,
        notes: str | None = None,
    ) -> Assignment | None:
        reclaimed_at = self._now_iso() if reclaimed else None
        with self._lock:
            self._conn.execute(
                """
                UPDATE assignments
                SET status = ?,
                    reclaimed_at = COALESCE(?, reclaimed_at),
                    notes = COALESCE(?, notes)
                WHERE id = ?
                """,
                (status, reclaimed_at, notes, assignment_id),
            )
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
        return self._row_to_model(row)

    def update_notes(self, assignment_id: int, notes: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE assignments SET notes = ? WHERE id = ?",
                (notes, assignment_id),
            )

    def get_active_assignments(self) -> list[Assignment]:
        return self.list_assignments(statuses=("active",), limit=500)
