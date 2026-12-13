"""SQLite persistence for image-drop.

A single connection guarded by a re-entrant lock; every public method is
safe to call from FastAPI's threadpool. All timestamps are Unix epoch
seconds (float) and are supplied by the caller so behaviour is testable.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

TERMINAL_STATUSES = ("declined", "downloaded", "expired", "failed", "canceled")
ACTIVE_STATUSES = ("pending", "accepted")

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    token_hash  TEXT UNIQUE,
    is_host     INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    last_seen   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id            TEXT PRIMARY KEY,
    stored_name   TEXT NOT NULL,
    original_name TEXT NOT NULL,
    size          INTEGER NOT NULL,
    mime          TEXT NOT NULL,
    created_at    REAL NOT NULL,
    deleted_at    REAL
);

CREATE TABLE IF NOT EXISTS transfers (
    id           TEXT PRIMARY KEY,
    batch_id     TEXT NOT NULL,
    file_id      TEXT NOT NULL REFERENCES files(id),
    sender_id    TEXT NOT NULL REFERENCES devices(id),
    recipient_id TEXT NOT NULL REFERENCES devices(id),
    status       TEXT NOT NULL,
    message      TEXT NOT NULL DEFAULT '',
    error        TEXT,
    created_at   REAL NOT NULL,
    accepted_at  REAL,
    resolved_at  REAL,
    expires_at   REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_transfers_recipient ON transfers(recipient_id, status);
CREATE INDEX IF NOT EXISTS idx_transfers_sender ON transfers(sender_id, status);
CREATE INDEX IF NOT EXISTS idx_transfers_file ON transfers(file_id);
CREATE INDEX IF NOT EXISTS idx_transfers_status ON transfers(status, expires_at);
"""


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- devices ---------------------------------------------------------

    def create_device(
        self, device_id: str, name: str, token_hash: str, is_host: bool, now: float
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                "INSERT INTO devices (id, name, token_hash, is_host, created_at, last_seen)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (device_id, name, token_hash, 1 if is_host else 0, now, now),
            )
            self._conn.commit()
        return self.get_device(device_id)  # type: ignore[return-value]

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            return _row(
                self._conn.execute(
                    "SELECT * FROM devices WHERE id = ?", (device_id,)
                ).fetchone()
            )

    def get_device_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        with self._lock:
            return _row(
                self._conn.execute(
                    "SELECT * FROM devices WHERE token_hash = ?", (token_hash,)
                ).fetchone()
            )

    def get_host_device(self) -> dict[str, Any] | None:
        with self._lock:
            return _row(
                self._conn.execute(
                    "SELECT * FROM devices WHERE is_host = 1 ORDER BY created_at LIMIT 1"
                ).fetchone()
            )

    def rename_device(self, device_id: str, name: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET name = ? WHERE id = ?", (name, device_id)
            )
            self._conn.commit()

    def touch_device(self, device_id: str, now: float) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET last_seen = ? WHERE id = ?", (now, device_id)
            )
            self._conn.commit()

    def update_host_token(
        self, device_id: str, name: str, token_hash: str, now: float
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET name = ?, token_hash = ?, last_seen = ? WHERE id = ?",
                (name, token_hash, now, device_id),
            )
            self._conn.commit()

    def update_device_session(
        self, device_id: str, name: str, token_hash: str, now: float
    ) -> None:
        """Re-issue a session for an already-joined device."""
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET name = ?, token_hash = ?, last_seen = ? WHERE id = ?",
                (name, token_hash, now, device_id),
            )
            self._conn.commit()

    def list_devices(self) -> list[dict[str, Any]]:
        """Devices with a live session (restarts leave session-less rows)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM devices WHERE token_hash IS NOT NULL"
                " ORDER BY last_seen DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_tokens(self) -> None:
        """Invalidate every session (called on server start)."""
        with self._lock:
            self._conn.execute("UPDATE devices SET token_hash = NULL")
            self._conn.commit()

    # -- files / transfers ------------------------------------------------

    def create_files_and_transfers(
        self,
        files: Iterable[dict[str, Any]],
        transfers: Iterable[dict[str, Any]],
    ) -> None:
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.executemany(
                    "INSERT INTO files"
                    " (id, stored_name, original_name, size, mime, created_at, deleted_at)"
                    " VALUES (:id, :stored_name, :original_name, :size, :mime, :created_at, NULL)",
                    list(files),
                )
                self._conn.executemany(
                    "INSERT INTO transfers"
                    " (id, batch_id, file_id, sender_id, recipient_id, status, message,"
                    "  error, created_at, accepted_at, resolved_at, expires_at)"
                    " VALUES (:id, :batch_id, :file_id, :sender_id, :recipient_id, :status,"
                    "  :message, NULL, :created_at, NULL, NULL, :expires_at)",
                    list(transfers),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def get_file(self, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            return _row(
                self._conn.execute(
                    "SELECT * FROM files WHERE id = ?", (file_id,)
                ).fetchone()
            )

    def mark_file_deleted(self, file_id: str, now: float) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE files SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
                (now, file_id),
            )
            self._conn.commit()

    def get_transfer(self, transfer_id: str) -> dict[str, Any] | None:
        with self._lock:
            return _row(
                self._conn.execute(
                    "SELECT * FROM transfers WHERE id = ?", (transfer_id,)
                ).fetchone()
            )

    def get_transfer_with_file(self, transfer_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT t.*, f.stored_name, f.original_name, f.size, f.mime,"
                "       f.deleted_at AS file_deleted_at"
                " FROM transfers t JOIN files f ON f.id = t.file_id"
                " WHERE t.id = ?",
                (transfer_id,),
            ).fetchone()
        return _row(row)

    def set_transfer_status(
        self,
        transfer_id: str,
        status: str,
        now: float,
        *,
        expected: Iterable[str] | None = None,
        error: str | None = None,
    ) -> bool:
        """Transition a transfer. Returns True if a row changed."""
        sql = "UPDATE transfers SET status = ?, resolved_at = ?, error = ? WHERE id = ?"
        params: list[Any] = [status, now, error, transfer_id]
        if expected is not None:
            expected = tuple(expected)
            placeholders = ",".join("?" for _ in expected)
            sql += f" AND status IN ({placeholders})"
            params.extend(expected)
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur.rowcount > 0

    def mark_accepted(self, transfer_id: str, now: float) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE transfers SET status = 'accepted', accepted_at = ?"
                " WHERE id = ? AND status = 'pending'",
                (now, transfer_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_downloaded(self, transfer_id: str, now: float) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE transfers SET status = 'downloaded', resolved_at = ?"
                " WHERE id = ? AND status = 'accepted'",
                (now, transfer_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_transfers_for_device(
        self, device_id: str, limit: int = 200
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.*, f.original_name, f.size, f.mime,"
                "       f.deleted_at AS file_deleted_at,"
                "       s.name AS sender_name, r.name AS recipient_name"
                " FROM transfers t"
                " JOIN files f ON f.id = t.file_id"
                " JOIN devices s ON s.id = t.sender_id"
                " JOIN devices r ON r.id = t.recipient_id"
                " WHERE t.sender_id = ? OR t.recipient_id = ?"
                " ORDER BY t.created_at DESC LIMIT ?",
                (device_id, device_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    _TRANSFER_SELECT = (
        "SELECT t.*, f.original_name, f.size, f.mime,"
        "       f.deleted_at AS file_deleted_at,"
        "       s.name AS sender_name, r.name AS recipient_name"
        " FROM transfers t"
        " JOIN files f ON f.id = t.file_id"
        " JOIN devices s ON s.id = t.sender_id"
        " JOIN devices r ON r.id = t.recipient_id"
    )

    def list_active_transfers_for_device(
        self, device_id: str
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                self._TRANSFER_SELECT
                + " WHERE (t.sender_id = ? OR t.recipient_id = ?)"
                " AND t.status IN ('pending', 'accepted')"
                " ORDER BY t.created_at DESC",
                (device_id, device_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_history_transfers_for_device(
        self, device_id: str, limit: int = 60
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                self._TRANSFER_SELECT
                + " WHERE (t.sender_id = ? OR t.recipient_id = ?)"
                " AND t.status NOT IN ('pending', 'accepted')"
                " ORDER BY COALESCE(t.resolved_at, t.created_at) DESC LIMIT ?",
                (device_id, device_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def stored_names(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT stored_name FROM files"
            ).fetchall()
        return {r["stored_name"] for r in rows}

    def expire_overdue(
        self, now: float, exclude_file_ids: Iterable[str] = ()
    ) -> int:
        """Expire what ran out of time.

        Accepted transfers of ``exclude_file_ids`` (being downloaded right now)
        may finish; transfers nobody accepted always expire on time.
        """
        excluded = set(exclude_file_ids)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, file_id, status FROM transfers"
                " WHERE status IN ('pending', 'accepted') AND expires_at <= ?",
                (now,),
            ).fetchall()
            ids = [
                r["id"]
                for r in rows
                if r["status"] == "pending" or r["file_id"] not in excluded
            ]
            if not ids:
                return 0
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                "UPDATE transfers SET status = 'expired', resolved_at = ?"
                f" WHERE id IN ({placeholders})",
                [now, *ids],
            )
            self._conn.commit()
        return len(ids)

    def expire_all_active(self, now: float) -> int:
        """Expire everything still live (used on startup)."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE transfers SET status = 'expired', resolved_at = ?"
                " WHERE status IN ('pending', 'accepted')",
                (now,),
            )
            self._conn.commit()
            return cur.rowcount

    def files_without_active_transfers(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT f.* FROM files f"
                " WHERE f.deleted_at IS NULL AND NOT EXISTS ("
                "   SELECT 1 FROM transfers t"
                "   WHERE t.file_id = f.id AND t.status IN ('pending', 'accepted')"
                " )"
            ).fetchall()
        return [dict(r) for r in rows]

    def files_not_deleted(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT f.* FROM files f WHERE f.deleted_at IS NULL"
            ).fetchall()
        return [dict(r) for r in rows]

    def fail_active_transfers_for_file(
        self, file_id: str, now: float, error: str
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE transfers SET status = 'failed', resolved_at = ?, error = ?"
                " WHERE file_id = ? AND status IN ('pending', 'accepted')",
                (now, error, file_id),
            )
            self._conn.commit()
            return cur.rowcount

    def counts(self) -> dict[str, int]:
        with self._lock:
            result: dict[str, int] = {}
            for table in ("devices", "files", "transfers"):
                result[table] = self._conn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
        return result
