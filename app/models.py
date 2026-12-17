from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from .database import Database


@dataclass
class Call:
    call_id: str
    contact_id: str | None
    member_id: str | None
    extension: str
    phone: str
    caller_id_number: str | None = None
    provider: str | None = None
    direction: str = "outbound"
    status: str = "initiated"
    answered: bool = False
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    answered_at: str | None = None
    ended_at: str | None = None
    duration_seconds: int = 0
    employee_channel_id: str | None = None
    # Every leg rung for this call, comma separated. A primary number rings the
    # customer's devices together, so more than one exists until somebody answers.
    employee_channel_ids: str = ""
    customer_channel_id: str | None = None
    bridge_id: str | None = None
    recording_name: str | None = None
    recording_format: str | None = None
    recording_status: str | None = None
    recording_error: str | None = None
    recording_path: str | None = None
    disposition: str | None = None
    notes: str | None = None
    owner_user_id: int | None = None
    routing_plan: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("routing_plan", None)
        return data


_COLUMNS = (
    "call_id", "contact_id", "member_id", "extension", "phone", "caller_id_number", "provider", "direction", "status",
    "answered", "started_at", "answered_at", "ended_at", "duration_seconds", "employee_channel_id",
    "employee_channel_ids", "customer_channel_id", "bridge_id", "recording_name", "recording_format", "recording_status",
    "recording_error", "recording_path", "disposition", "notes", "owner_user_id", "routing_plan",
)


class CallStore:
    """SQLite-backed call state shared by the HTTP and ARI worker processes."""

    def __init__(self, path: str = "/app/instance/calls.db") -> None:
        uri = path if "://" in path else f"sqlite:///{path}"
        self.database = Database(uri)
        self.path = Path(path) if not self.database.is_mysql else None
        self._lock = Lock()
        self._init_db()

    def _connect(self):
        return self.database.connect()

    def _init_db(self) -> None:
        if self.database.is_mysql:
            self.database.create_all()
            return
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS calls (
                    call_id TEXT PRIMARY KEY,
                    contact_id TEXT,
                    member_id TEXT,
                    extension TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    caller_id_number TEXT,
                    provider TEXT,
                    direction TEXT NOT NULL,
                    status TEXT NOT NULL,
                    answered INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    answered_at TEXT,
                    ended_at TEXT,
                    duration_seconds INTEGER NOT NULL DEFAULT 0,
                    employee_channel_id TEXT,
                    employee_channel_ids TEXT NOT NULL DEFAULT '',
                    customer_channel_id TEXT,
                    bridge_id TEXT,
                    recording_name TEXT,
                    recording_format TEXT,
                    recording_status TEXT,
                    recording_path TEXT,
                    disposition TEXT,
                    notes TEXT
                )
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(calls)").fetchall()}
            if "recording_error" not in columns:
                db.execute("ALTER TABLE calls ADD COLUMN recording_error TEXT")
            if "routing_plan" not in columns:
                db.execute("ALTER TABLE calls ADD COLUMN routing_plan TEXT")
            if "owner_user_id" not in columns:
                db.execute("ALTER TABLE calls ADD COLUMN owner_user_id INTEGER")
            if "caller_id_number" not in columns:
                db.execute("ALTER TABLE calls ADD COLUMN caller_id_number TEXT")
            if "employee_channel_ids" not in columns:
                db.execute("ALTER TABLE calls ADD COLUMN employee_channel_ids TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE INDEX IF NOT EXISTS idx_calls_employee_channel ON calls(employee_channel_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_calls_customer_channel ON calls(customer_channel_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_calls_recording_name ON calls(recording_name)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_calls_started_at ON calls(started_at)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_calls_owner_started_at ON calls(owner_user_id,started_at)")

    @staticmethod
    def _from_row(row: Any | None) -> Call | None:
        if row is None:
            return None
        data = dict(row)
        data["answered"] = bool(data["answered"])
        return Call(**data)

    def create(self, call: Call) -> Call:
        resolver = getattr(self, "owner_resolver", None)
        if resolver and call.owner_user_id is None:
            call.owner_user_id = resolver(call.extension)
            if call.owner_user_id is None:
                call.owner_user_id = -1  # platform or unresolved: never infer a future tenant
        values = [getattr(call, col) for col in _COLUMNS]
        values[_COLUMNS.index("answered")] = int(call.answered)
        with self._lock, self._connect() as db:
            db.execute(
                f"INSERT INTO calls ({','.join(_COLUMNS)}) VALUES ({','.join('?' for _ in _COLUMNS)})",
                values,
            )
        return call

    def get(self, call_id: str) -> Call | None:
        with self._connect() as db:
            return self._from_row(db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone())

    def find_by_channel(self, channel_id: str) -> Call | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM calls WHERE employee_channel_id=? OR customer_channel_id=? ORDER BY started_at DESC LIMIT 1",
                (channel_id, channel_id),
            ).fetchone()
            return self._from_row(row)

    def find_by_recording(self, recording_name: str) -> Call | None:
        with self._connect() as db:
            return self._from_row(db.execute("SELECT * FROM calls WHERE recording_name=? LIMIT 1", (recording_name,)).fetchone())

    def update(self, call_id: str, **changes: Any) -> Call | None:
        valid = {key: value for key, value in changes.items() if key in _COLUMNS and key != "call_id"}
        if not valid:
            return self.get(call_id)
        if "answered" in valid:
            valid["answered"] = int(bool(valid["answered"]))
        with self._lock, self._connect() as db:
            assignments = ",".join(f"{key}=?" for key in valid)
            values = list(valid.values()) + [call_id]
            db.execute(f"UPDATE calls SET {assignments} WHERE call_id=?", values)
            return self._from_row(db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone())

    def finish_once(self, call_id: str, *, status: str, ended_at: str, duration_seconds: int) -> Call | None:
        """Persist the terminal transition once, even across worker instances.

        A failed call is terminal only once ended_at is set: originate errors
        can set status=failed before teardown has run.
        """
        with self._lock, self._connect() as db:
            result = db.execute(
                "UPDATE calls SET status=?,ended_at=?,duration_seconds=? "
                "WHERE call_id=? AND ended_at IS NULL",
                (status, ended_at, duration_seconds, call_id),
            )
            if not result.rowcount:
                return None
            return self._from_row(db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone())

    def all(self) -> list[Call]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM calls ORDER BY started_at DESC").fetchall()
        return [self._from_row(row) for row in rows if row is not None]

    def mark_recording_finalizing(self, call_id: str) -> None:
        """Never downgrade a finish event that won the teardown race."""
        with self._lock, self._connect() as db:
            db.execute(
                "UPDATE calls SET recording_status='finalizing' "
                "WHERE call_id=? AND recording_status='recording'", (call_id,),
            )

    def mark_recording_failed(self, call_id: str, error: str) -> Call | None:
        """A delayed start error must not undo a finish event or user deletion."""
        with self._lock, self._connect() as db:
            db.execute("UPDATE calls SET recording_status='failed',recording_error=? WHERE call_id=? AND (recording_status IS NULL OR recording_status IN ('recording','finalizing','failed'))", (error, call_id))
            return self._from_row(db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone())

    def reconcile_recording(self, call_id: str, *, recording_format: str | None, recording_path: str | None) -> Call | None:
        """A stale recovery result must never resurrect user-deleted audio."""
        with self._lock, self._connect() as db:
            result = db.execute(
                "UPDATE calls SET recording_status='finalized',recording_error=NULL,recording_format=?,recording_path=? "
                "WHERE call_id=? AND recording_status IN ('failed','recording','finalizing')",
                (recording_format, recording_path, call_id),
            )
            if not result.rowcount:
                return None
            return self._from_row(db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone())

    def stale_recordings(self) -> list[Call]:
        """Calls whose recording started but never reported finished.

        The RecordingFinished event can be missed when the ARI worker restarts
        at the wrong second; Asterisk may have stored the file while the row
        stays 'recording' or 'finalizing' until something reconciles it.
        """
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM calls WHERE recording_name IS NOT NULL AND recording_status IN ('recording','finalizing')"
            ).fetchall()
            # A start response can be lost after Asterisk has already begun
            # writing. Positive stored-file evidence can repair that false failure.
            failed = db.execute("SELECT * FROM calls WHERE recording_name IS NOT NULL AND recording_status='failed' AND ended_at IS NOT NULL ORDER BY ended_at DESC LIMIT 200").fetchall()
        return [self._from_row(row) for row in [*rows, *failed] if row is not None]

    def search(
        self,
        *,
        extension: str | None = None,
        extensions: list[str] | None = None,
        status: str | None = None,
        recordings_only: bool = False,
        query: str | None = None,
        number: str | None = None,
        limit: int = 50,
        offset: int = 0,
        owner_user_id: int | None = None,
    ) -> tuple[list[Call], int]:
        """Return a filtered, paginated call list and total result count."""
        clauses: list[str] = []
        values: list[Any] = []
        if owner_user_id is not None:
            clauses.append("owner_user_id=?")
            values.append(owner_user_id)
        if extension:
            clauses.append("extension=?")
            values.append(extension)
        elif extensions is not None:
            if not extensions:
                clauses.append("1=0")
            else:
                clauses.append(f"extension IN ({','.join('?' for _ in extensions)})")
                values.extend(extensions)
        if status:
            clauses.append("status=?")
            values.append(status)
        if number:
            clauses.append("caller_id_number=?")
            values.append(number)
        if recordings_only:
            # A failed recording is still a recording attempt the console must
            # show - hiding it is what makes "the recording is not saving" look
            # like silence instead of a named outcome. Only user-deleted rows
            # leave the list.
            clauses.append("(recording_name IS NOT NULL OR recording_status='failed') AND COALESCE(recording_status,'') != 'deleted'")
        if query:
            clauses.append("(phone LIKE ? OR call_id LIKE ? OR contact_id LIKE ? OR member_id LIKE ?)")
            pattern = f"%{query}%"
            values.extend([pattern, pattern, pattern, pattern])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as db:
            total = int(db.execute(f"SELECT COUNT(*) FROM calls{where}", values).fetchone()[0])
            rows = db.execute(
                f"SELECT * FROM calls{where} ORDER BY started_at DESC LIMIT ? OFFSET ?",
                [*values, limit, offset],
            ).fetchall()
        return [self._from_row(row) for row in rows if row is not None], total

    def summary(self, extension: str | None = None, extensions: list[str] | None = None, owner_user_id: int | None = None) -> dict[str, int]:
        if extension:
            where, values = " WHERE extension=?", (extension,)
        elif extensions is not None:
            where = f" WHERE extension IN ({','.join('?' for _ in extensions)})" if extensions else " WHERE 1=0"
            values = tuple(extensions)
        else:
            where, values = "", ()
        if owner_user_id is not None:
            where += (" AND " if where else " WHERE ") + "owner_user_id=?"
            values = (*values, owner_user_id)
        with self._connect() as db:
            row = db.execute(f"""
                SELECT COUNT(*) AS total,
                    SUM(CASE WHEN answered=1 THEN 1 ELSE 0 END) AS answered,
                    SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN recording_status='finalized' THEN 1 ELSE 0 END) AS recordings
                FROM calls{where}
            """, values).fetchone()
        return {key: int(row[key] or 0) for key in ("total", "answered", "failed", "recordings")}
