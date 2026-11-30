"""Durable, content-free lifecycle journal for a foreground controller.

This is deliberately separate from the review ledger's accepted protocol
records.  It answers a different question: did a controller plan, dispatch,
or lose a host child while processing a persisted run?  It never stores a
prompt, model output, artifact bytes, or target path.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time
from typing import Any, Iterator


class ControllerJournalError(RuntimeError):
    """A controller lifecycle operation could not be made durable."""


class ControllerAlreadyRunning(ControllerJournalError):
    """Another foreground controller owns the state-root lock."""


class ControllerJournal:
    """Owner-local scheduling facts for one controller state root."""

    def __init__(self, database_path: Path | str) -> None:
        self.database_path = Path(database_path)
        self.lock_path = self.database_path.parent / "controller.lock"
        self._lock_handle: Any | None = None

    def initialize(self) -> None:
        root = self.database_path.parent
        if root.exists():
            if not root.is_dir():
                raise ControllerJournalError("controller state parent must be a directory")
            if stat.S_IMODE(root.stat().st_mode) & 0o077:
                raise PermissionError("controller state directory must be owner-only")
        else:
            root.mkdir(parents=True, mode=0o700)
        if self.database_path.exists() and not self.database_path.is_file():
            raise ControllerJournalError("controller journal path must be a regular file")
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS controller_sessions (
                    session_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    project_key TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('RUNNING', 'COMPLETE', 'PARTIAL', 'ABANDONED')),
                    started_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    completed_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS controller_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES controller_sessions(session_id) ON DELETE CASCADE,
                    run_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('reviewer', 'proposer', 'proposal-assessor')),
                    contract_sha256 TEXT NOT NULL,
                    handoff_sha256 TEXT NOT NULL,
                    prompt_sha256 TEXT NOT NULL,
                    prompt_utf8_bytes INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('PLANNED', 'DISPATCHED', 'FINISHED', 'ABANDONED')),
                    outcome TEXT,
                    child_thread_id TEXT,
                    planned_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    completed_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS controller_attempts_by_batch_state
                    ON controller_attempts(session_id, state);
                CREATE INDEX IF NOT EXISTS controller_attempts_by_run
                    ON controller_attempts(run_id, role, state);
                """
            )
        self.database_path.chmod(0o600)

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Prevent two foreground controllers from dispatching the same batch."""
        self.initialize()
        handle = self.lock_path.open("a+", encoding="utf-8")
        self.lock_path.chmod(0o600)
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ControllerAlreadyRunning("CONTROLLER_ALREADY_RUNNING") from error
            self._lock_handle = handle
            yield
        finally:
            self._lock_handle = None
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def abandon_inflight_for_batch(self, batch_id: str, *, now: int | None = None) -> list[str]:
        """Close only orphaned attempts from a former process before resume."""
        moment = self._now() if now is None else now
        with self._transaction() as connection:
            rows = connection.execute(
                """
                SELECT a.attempt_id FROM controller_attempts AS a
                JOIN controller_sessions AS s ON s.session_id = a.session_id
                WHERE s.batch_id = ? AND a.state IN ('PLANNED', 'DISPATCHED')
                """,
                (batch_id,),
            ).fetchall()
            attempt_ids = [str(row["attempt_id"]) for row in rows]
            connection.execute(
                """
                UPDATE controller_attempts SET state = 'ABANDONED', outcome = 'controller-restarted',
                    updated_at = ?, completed_at = ?
                WHERE attempt_id IN (
                    SELECT a.attempt_id FROM controller_attempts AS a
                    JOIN controller_sessions AS s ON s.session_id = a.session_id
                    WHERE s.batch_id = ? AND a.state IN ('PLANNED', 'DISPATCHED')
                )
                """,
                (moment, moment, batch_id),
            )
            connection.execute(
                """
                UPDATE controller_sessions SET state = 'ABANDONED', updated_at = ?, completed_at = ?
                WHERE batch_id = ? AND state = 'RUNNING'
                """,
                (moment, moment, batch_id),
            )
        return attempt_ids

    def start_session(self, *, batch_id: str, project_key: str, now: int | None = None) -> str:
        moment = self._now() if now is None else now
        session_id = f"controller_{secrets.token_hex(12)}"
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO controller_sessions (
                    session_id, batch_id, project_key, state, started_at, updated_at, completed_at
                ) VALUES (?, ?, ?, 'RUNNING', ?, ?, NULL)
                """,
                (session_id, batch_id, project_key, moment, moment),
            )
        return session_id

    def plan_attempt(self, *, session_id: str, run_id: str, role: str, inline_handoff: dict[str, object], now: int | None = None) -> str:
        if role not in {"reviewer", "proposer", "proposal-assessor"}:
            raise ControllerJournalError("unsupported controller role")
        fields = ("contract_sha256", "handoff_sha256", "prompt_sha256", "prompt_utf8_bytes")
        if any(field not in inline_handoff for field in fields):
            raise ControllerJournalError("inline handoff lacks lifecycle fidelity fields")
        attempt_id = f"attempt_{secrets.token_hex(12)}"
        moment = self._now() if now is None else now
        with self._transaction() as connection:
            session = connection.execute(
                "SELECT state FROM controller_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if session is None or session["state"] != "RUNNING":
                raise ControllerJournalError("controller session is not running")
            connection.execute(
                """
                INSERT INTO controller_attempts (
                    attempt_id, session_id, run_id, role, contract_sha256, handoff_sha256,
                    prompt_sha256, prompt_utf8_bytes, state, outcome, child_thread_id,
                    planned_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PLANNED', NULL, NULL, ?, ?, NULL)
                """,
                (
                    attempt_id, session_id, run_id, role,
                    str(inline_handoff["contract_sha256"]), str(inline_handoff["handoff_sha256"]),
                    str(inline_handoff["prompt_sha256"]), int(inline_handoff["prompt_utf8_bytes"]),
                    moment, moment,
                ),
            )
        return attempt_id

    def mark_dispatched(self, attempt_id: str, *, child_thread_id: str, now: int | None = None) -> None:
        if not child_thread_id:
            raise ControllerJournalError("child thread id is required")
        moment = self._now() if now is None else now
        self._advance_attempt(attempt_id, from_states={"PLANNED"}, state="DISPATCHED", child_thread_id=child_thread_id, now=moment)

    def finish_attempt(self, attempt_id: str, *, outcome: str, now: int | None = None) -> None:
        if outcome not in {"host-final", "host-failure", "output-rejected", "ledger-rejected"}:
            raise ControllerJournalError("unsupported controller attempt outcome")
        moment = self._now() if now is None else now
        self._advance_attempt(attempt_id, from_states={"PLANNED", "DISPATCHED"}, state="FINISHED", outcome=outcome, now=moment)

    def finish_session(self, session_id: str, *, state: str, now: int | None = None) -> None:
        if state not in {"COMPLETE", "PARTIAL"}:
            raise ControllerJournalError("unsupported controller session result")
        moment = self._now() if now is None else now
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE controller_sessions SET state = ?, updated_at = ?, completed_at = ?
                WHERE session_id = ? AND state = 'RUNNING'
                """,
                (state, moment, moment, session_id),
            )
            if cursor.rowcount != 1:
                raise ControllerJournalError("controller session cannot finish")

    def list_attempts(self, session_id: str) -> list[dict[str, object]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM controller_attempts WHERE session_id = ? ORDER BY rowid", (session_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def _advance_attempt(
        self, attempt_id: str, *, from_states: set[str], state: str, now: int,
        child_thread_id: str | None = None, outcome: str | None = None,
    ) -> None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT state FROM controller_attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row is None or row["state"] not in from_states:
                raise ControllerJournalError("controller attempt cannot advance")
            connection.execute(
                """
                UPDATE controller_attempts
                SET state = ?, outcome = COALESCE(?, outcome), child_thread_id = COALESCE(?, child_thread_id),
                    updated_at = ?, completed_at = CASE WHEN ? = 'FINISHED' THEN ? ELSE completed_at END
                WHERE attempt_id = ?
                """,
                (state, outcome, child_thread_id, now, state, now, attempt_id),
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()

    @staticmethod
    def _now() -> int:
        return int(time.time())
