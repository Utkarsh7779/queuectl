"""Persistence layer (SQLite).

Concurrency model
-----------------
Workers are independent OS processes, so the database is the only
synchronisation point. Two guarantees matter:

1. **No duplicate execution.** `claim()` runs inside a `BEGIN IMMEDIATE`
   transaction, which takes SQLite's RESERVED lock before the SELECT. Writers
   are therefore serialised across processes: the select-then-update is atomic,
   and the UPDATE additionally re-checks the state as a belt-and-braces guard.
2. **No lost jobs.** A claim grants a time-bounded lease that the owning worker
   renews via heartbeat. If a worker is SIGKILLed mid-job, the lease expires and
   `reclaim_expired()` returns the job to the queue as a failed attempt.

WAL mode lets the many readers (`status`, `list`) run without blocking workers.
"""

from __future__ import annotations

import os
import socket
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from typing import Dict, Iterable, List, Optional

from .config import Config
from .models import Job, State
from .utils import iso_in, now_iso, to_iso, truncate, utcnow

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,
    command          TEXT NOT NULL,
    state            TEXT NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    max_retries      INTEGER NOT NULL,
    priority         INTEGER NOT NULL DEFAULT 0,
    timeout          INTEGER NOT NULL DEFAULT 0,
    run_at           TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    started_at       TEXT,
    finished_at      TEXT,
    worker_id        TEXT,
    lease_expires_at TEXT,
    exit_code        INTEGER,
    last_error       TEXT,
    duration_ms      INTEGER,
    stdout           TEXT NOT NULL DEFAULT '',
    stderr           TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs (state, run_at, priority);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs (state, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs (state, lease_expires_at);

-- Schema v2 (additive). One row per execution, written inside the same
-- transaction that settles the job. This records what already happens; it does
-- not change any lifecycle semantics. `jobs` keeps the latest attempt for the
-- CLI's fast path, this keeps the full history for the dashboard drawer.
-- Deliberately NOT UNIQUE(job_id, attempt): `dlq retry` resets the counter to
-- 0, so attempt numbers legitimately repeat across runs. Order by `id`.
CREATE TABLE IF NOT EXISTS job_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    attempt     INTEGER NOT NULL,
    outcome     TEXT NOT NULL,
    worker_id   TEXT,
    exit_code   INTEGER,
    duration_ms INTEGER,
    error       TEXT,
    stdout      TEXT NOT NULL DEFAULT '',
    stderr      TEXT NOT NULL DEFAULT '',
    started_at  TEXT,
    finished_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attempts_job ON job_attempts (job_id, id);

CREATE TABLE IF NOT EXISTS config (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workers (
    id             TEXT PRIMARY KEY,
    pid            INTEGER NOT NULL,
    host           TEXT NOT NULL,
    status         TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    last_heartbeat TEXT NOT NULL,
    stop_requested INTEGER NOT NULL DEFAULT 0,
    current_job_id TEXT,
    jobs_processed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class JobNotFoundError(KeyError):
    """Subclasses KeyError for `except KeyError` ergonomics, but str()s cleanly
    (KeyError's default __str__ wraps the message in repr quotes)."""

    def __str__(self) -> str:
        return self.args[0] if self.args else ""


class DuplicateJobError(ValueError):
    pass


def default_data_dir() -> str:
    return os.environ.get(
        "QUEUECTL_HOME", os.path.join(os.path.expanduser("~"), ".queuectl")
    )


class Store:
    """Thread- and process-safe handle on the queue database."""

    def __init__(self, data_dir: Optional[str] = None):
        self.data_dir = os.path.abspath(data_dir or default_data_dir())
        os.makedirs(self.data_dir, exist_ok=True)
        self.log_dir = os.path.join(self.data_dir, "logs")
        os.makedirs(self.log_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "queue.db")
        self._local = threading.local()
        self._init_schema()
        self.config = Config(self)

    # ---------------------------------------------------------------- plumbing

    @property
    def conn(self) -> sqlite3.Connection:
        """One connection per thread; sqlite3 objects are not thread-safe."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def _write_tx(self):
        """Serialised write transaction (RESERVED lock taken up front)."""
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def _init_schema(self) -> None:
        # `executescript` implicitly commits any open transaction, so it cannot
        # run inside `_write_tx`. Every statement is idempotent (IF NOT EXISTS /
        # INSERT OR IGNORE), and busy_timeout covers concurrent initialisation.
        conn = self.conn
        conn.executescript(SCHEMA)
        # Idempotent migration marker. Every v2 statement above is additive and
        # IF NOT EXISTS, so a v1 database upgrades in place with no data touched.
        conn.execute(
            """INSERT INTO meta (key, value) VALUES ('schema_version', ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (str(SCHEMA_VERSION),),
        )

    # ------------------------------------------------------------------ config

    def get_config_value(self, key: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT value FROM config WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_config_value(self, key: str, value: str) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "INSERT INTO config (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def delete_config_value(self, key: str) -> None:
        with self._write_tx() as conn:
            conn.execute("DELETE FROM config WHERE key = ?", (key,))

    def all_config_values(self) -> Dict[str, str]:
        rows = self.conn.execute("SELECT key, value FROM config").fetchall()
        return {row["key"]: row["value"] for row in rows}

    # -------------------------------------------------------------------- jobs

    def enqueue(
        self,
        command: str,
        job_id: Optional[str] = None,
        max_retries: Optional[int] = None,
        priority: int = 0,
        timeout: Optional[int] = None,
        run_at: Optional[str] = None,
        delay: float = 0.0,
    ) -> Job:
        if not command or not str(command).strip():
            raise ValueError("job 'command' must be a non-empty string")

        now = now_iso()
        job = Job(
            id=job_id or uuid.uuid4().hex[:12],
            command=str(command),
            state=State.PENDING,
            attempts=0,
            # Snapshot the policy at enqueue time so a later `config set` cannot
            # retroactively change how many attempts an in-flight job gets.
            max_retries=(
                int(max_retries)
                if max_retries is not None
                else self.config.get("max-retries")
            ),
            priority=int(priority),
            timeout=(
                int(timeout) if timeout is not None else self.config.get("job-timeout")
            ),
            run_at=run_at or (iso_in(delay) if delay else now),
            created_at=now,
            updated_at=now,
        )
        if job.max_retries < 0:
            raise ValueError("max_retries must be 0 or greater")
        if job.timeout < 0:
            raise ValueError("timeout must be 0 or greater")

        try:
            with self._write_tx() as conn:
                conn.execute(
                    """INSERT INTO jobs (id, command, state, attempts, max_retries,
                                         priority, timeout, run_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        job.id,
                        job.command,
                        job.state,
                        job.attempts,
                        job.max_retries,
                        job.priority,
                        job.timeout,
                        job.run_at,
                        job.created_at,
                        job.updated_at,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateJobError(f"job id '{job.id}' already exists") from exc
        return job

    def get(self, job_id: str) -> Job:
        row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise JobNotFoundError(f"no job with id '{job_id}'")
        return Job.from_row(row)

    def list_jobs(
        self,
        state: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        q: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> List[Job]:
        """List jobs, newest first.

        `cursor` is a keyset cursor ("<created_at>|<id>") and takes precedence
        over `offset`. Keyset paging is stable while rows are being inserted;
        OFFSET is not, and this table is written to constantly.
        """
        sql = "SELECT * FROM jobs"
        where: List[str] = []
        params: List[object] = []
        if state:
            where.append("state = ?")
            params.append(state)
        if q:
            where.append("(id LIKE ? OR command LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        if cursor:
            created_at, _, cursor_id = cursor.partition("|")
            # Tuple comparison over the same keys the ORDER BY uses.
            where.append("(created_at < ? OR (created_at = ? AND id < ?))")
            params.extend([created_at, created_at, cursor_id])
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(limit)
        if not cursor and offset:
            sql += " OFFSET ?"
            params.append(offset)
        return [Job.from_row(r) for r in self.conn.execute(sql, params).fetchall()]

    @staticmethod
    def cursor_for(job: Job) -> str:
        return f"{job.created_at}|{job.id}"

    def count_jobs(self, state: Optional[str] = None, q: Optional[str] = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM jobs"
        where: List[str] = []
        params: List[object] = []
        if state:
            where.append("state = ?")
            params.append(state)
        if q:
            where.append("(id LIKE ? OR command LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        if where:
            sql += " WHERE " + " AND ".join(where)
        return self.conn.execute(sql, params).fetchone()["n"]

    def throughput(self, window_seconds: float) -> Dict[str, object]:
        """Read-only completion stats over a trailing window.

        Uses `finished_at`, which only terminal transitions set, so this counts
        outcomes rather than attempts. Pure read: no lock contention with workers.
        """
        since = iso_in(-window_seconds)
        row = self.conn.execute(
            """SELECT
                   SUM(CASE WHEN state = 'completed' THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN state = 'dead' THEN 1 ELSE 0 END) AS dead,
                   AVG(CASE WHEN state = 'completed' THEN duration_ms END) AS avg_ms
               FROM jobs
              WHERE finished_at IS NOT NULL AND finished_at >= ?""",
            (since,),
        ).fetchone()
        completed = row["completed"] or 0
        dead = row["dead"] or 0
        finished = completed + dead
        minutes = window_seconds / 60.0
        return {
            "window_seconds": window_seconds,
            "completed": completed,
            "dead": dead,
            "per_minute": round(finished / minutes, 2) if minutes else 0.0,
            "failure_rate": round(dead / finished * 100, 1) if finished else None,
            "avg_duration_ms": round(row["avg_ms"], 1) if row["avg_ms"] else None,
        }

    def upcoming_retries(self, limit: int = 20) -> List[Job]:
        """Jobs in backoff, soonest first. This is what the retry rack renders."""
        rows = self.conn.execute(
            """SELECT * FROM jobs WHERE state = ? ORDER BY run_at ASC LIMIT ?""",
            (State.FAILED, limit),
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def counts_by_state(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) AS n FROM jobs GROUP BY state"
        ).fetchall()
        counts = {state: 0 for state in State.ALL}
        for row in rows:
            counts[row["state"]] = row["n"]
        return counts

    def claim(self, worker_id: str) -> Optional[Job]:
        """Atomically reserve the highest-priority runnable job, or return None.

        Increments `attempts` so the field always reflects executions started.
        """
        lease = self.config.get("lease-seconds")
        placeholders = ",".join("?" for _ in State.CLAIMABLE)
        with self._write_tx() as conn:
            now = now_iso()
            row = conn.execute(
                f"""SELECT * FROM jobs
                     WHERE state IN ({placeholders}) AND run_at <= ?
                     ORDER BY priority DESC, run_at ASC, created_at ASC
                     LIMIT 1""",
                (*State.CLAIMABLE, now),
            ).fetchone()
            if row is None:
                return None

            cursor = conn.execute(
                f"""UPDATE jobs
                       SET state = ?, worker_id = ?, attempts = attempts + 1,
                           started_at = ?, updated_at = ?, lease_expires_at = ?,
                           finished_at = NULL
                     WHERE id = ? AND state IN ({placeholders})""",
                (
                    State.PROCESSING,
                    worker_id,
                    now,
                    now,
                    iso_in(lease),
                    row["id"],
                    *State.CLAIMABLE,
                ),
            )
            if cursor.rowcount == 0:
                return None  # Lost a race; caller polls again.
            claimed = conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (row["id"],)
            ).fetchone()
            conn.execute(
                "UPDATE workers SET current_job_id = ? WHERE id = ?",
                (row["id"], worker_id),
            )
            return Job.from_row(claimed)

    def renew_lease(self, job_id: str, worker_id: str) -> bool:
        """Extend the lease of a job we still own. False means we lost it."""
        lease = self.config.get("lease-seconds")
        with self._write_tx() as conn:
            cursor = conn.execute(
                """UPDATE jobs SET lease_expires_at = ?, updated_at = ?
                    WHERE id = ? AND worker_id = ? AND state = ?""",
                (iso_in(lease), now_iso(), job_id, worker_id, State.PROCESSING),
            )
            return cursor.rowcount > 0

    def complete(
        self,
        job_id: str,
        worker_id: str,
        exit_code: int,
        stdout: str,
        stderr: str,
        duration_ms: int,
    ) -> None:
        cap = self.config.get("max-output-bytes")
        now = now_iso()
        with self._write_tx() as conn:
            conn.execute(
                """UPDATE jobs
                      SET state = ?, exit_code = ?, stdout = ?, stderr = ?,
                          duration_ms = ?, finished_at = ?, updated_at = ?,
                          last_error = NULL, lease_expires_at = NULL, worker_id = ?
                    WHERE id = ? AND worker_id = ?""",
                (
                    State.COMPLETED,
                    exit_code,
                    truncate(stdout, cap),
                    truncate(stderr, cap),
                    duration_ms,
                    now,
                    now,
                    worker_id,
                    job_id,
                    worker_id,
                ),
            )
            self._record_attempt(
                conn,
                job_id=job_id,
                outcome=State.COMPLETED,
                worker_id=worker_id,
                exit_code=exit_code,
                duration_ms=duration_ms,
                error=None,
                stdout=truncate(stdout, cap),
                stderr=truncate(stderr, cap),
                finished_at=now,
            )
            conn.execute(
                """UPDATE workers
                      SET current_job_id = NULL, jobs_processed = jobs_processed + 1
                    WHERE id = ?""",
                (worker_id,),
            )

    def _record_attempt(
        self,
        conn,
        job_id: str,
        outcome: str,
        worker_id: Optional[str],
        exit_code: Optional[int],
        duration_ms: Optional[int],
        error: Optional[str],
        stdout: str,
        stderr: str,
        finished_at: str,
    ) -> None:
        """Append to the attempt history. Caller must already hold the write tx."""
        row = conn.execute(
            "SELECT attempts, started_at FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None:
            return
        conn.execute(
            """INSERT INTO job_attempts (job_id, attempt, outcome, worker_id,
                                         exit_code, duration_ms, error, stdout,
                                         stderr, started_at, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id,
                row["attempts"],
                outcome,
                worker_id or None,
                exit_code,
                duration_ms,
                error,
                stdout,
                stderr,
                row["started_at"],
                finished_at,
            ),
        )

    def attempt_history(self, job_id: str) -> List[Dict[str, object]]:
        """Every recorded execution of a job, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM job_attempts WHERE job_id = ? ORDER BY id ASC", (job_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def fail(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        exit_code: Optional[int] = None,
        stdout: str = "",
        stderr: str = "",
        duration_ms: Optional[int] = None,
    ) -> str:
        """Record a failed attempt; schedule a retry or move the job to the DLQ.

        Returns the resulting state (`failed` or `dead`).
        """
        cap = self.config.get("max-output-bytes")
        base = self.config.get("backoff-base")
        max_backoff = self.config.get("max-backoff")
        now = now_iso()

        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT attempts, max_retries FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise JobNotFoundError(f"no job with id '{job_id}'")

            attempts, max_retries = row["attempts"], row["max_retries"]
            exhausted = attempts > max_retries
            if exhausted:
                state, run_at = State.DEAD, now
            else:
                state = State.FAILED
                delay = min(base**attempts, max_backoff)
                run_at = to_iso(utcnow()) if delay <= 0 else iso_in(delay)

            conn.execute(
                """UPDATE jobs
                      SET state = ?, run_at = ?, last_error = ?, exit_code = ?,
                          stdout = ?, stderr = ?, duration_ms = ?, updated_at = ?,
                          finished_at = ?, lease_expires_at = NULL
                    WHERE id = ?""",
                (
                    state,
                    run_at,
                    error,
                    exit_code,
                    truncate(stdout, cap),
                    truncate(stderr, cap),
                    duration_ms,
                    now,
                    now if state == State.DEAD else None,
                    job_id,
                ),
            )
            self._record_attempt(
                conn,
                job_id=job_id,
                outcome=state,
                worker_id=worker_id,
                exit_code=exit_code,
                duration_ms=duration_ms,
                error=error,
                stdout=truncate(stdout, cap),
                stderr=truncate(stderr, cap),
                finished_at=now,
            )
            if worker_id:
                conn.execute(
                    """UPDATE workers
                          SET current_job_id = NULL, jobs_processed = jobs_processed + 1
                        WHERE id = ?""",
                    (worker_id,),
                )
        return state

    def next_backoff_delay(self, attempts: int) -> float:
        base = self.config.get("backoff-base")
        return min(base**attempts, self.config.get("max-backoff"))

    def reclaim_expired(self) -> List[str]:
        """Recover jobs whose owning worker died without releasing the lease."""
        now = now_iso()
        rows = self.conn.execute(
            """SELECT id, worker_id FROM jobs
                WHERE state = ? AND lease_expires_at IS NOT NULL
                  AND lease_expires_at < ?""",
            (State.PROCESSING, now),
        ).fetchall()

        reclaimed: List[str] = []
        for row in rows:
            try:
                self.fail(
                    row["id"],
                    worker_id="",
                    error=f"lease expired; worker '{row['worker_id']}' presumed dead",
                    exit_code=None,
                )
                reclaimed.append(row["id"])
            except JobNotFoundError:
                continue
        return reclaimed

    # --------------------------------------------------------------------- DLQ

    def dlq_list(self, limit: int = 50) -> List[Job]:
        return self.list_jobs(state=State.DEAD, limit=limit)

    def dlq_retry(self, job_id: str, reset_attempts: bool = True) -> Job:
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT state FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise JobNotFoundError(f"no job with id '{job_id}'")
            if row["state"] != State.DEAD:
                raise ValueError(
                    f"job '{job_id}' is in state '{row['state']}', not '{State.DEAD}'"
                )
            now = now_iso()
            conn.execute(
                f"""UPDATE jobs
                       SET state = ?, run_at = ?, updated_at = ?, worker_id = NULL,
                           lease_expires_at = NULL, finished_at = NULL
                           {', attempts = 0' if reset_attempts else ''}
                     WHERE id = ?""",
                (State.PENDING, now, now, job_id),
            )
        return self.get(job_id)

    def dlq_retry_all(self, reset_attempts: bool = True) -> List[str]:
        ids = [job.id for job in self.dlq_list(limit=10_000)]
        for job_id in ids:
            self.dlq_retry(job_id, reset_attempts=reset_attempts)
        return ids

    def dlq_purge(self, job_id: Optional[str] = None) -> int:
        """Delete dead jobs. With `job_id`, delete just that one."""
        with self._write_tx() as conn:
            if job_id is None:
                cursor = conn.execute("DELETE FROM jobs WHERE state = ?", (State.DEAD,))
                conn.execute(
                    "DELETE FROM job_attempts WHERE job_id NOT IN (SELECT id FROM jobs)"
                )
                return cursor.rowcount
            row = conn.execute(
                "SELECT state FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise JobNotFoundError(f"no job with id '{job_id}'")
            if row["state"] != State.DEAD:
                raise ValueError(
                    f"job '{job_id}' is in state '{row['state']}', not '{State.DEAD}'"
                )
            cursor = conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            conn.execute("DELETE FROM job_attempts WHERE job_id = ?", (job_id,))
            return cursor.rowcount

    # ----------------------------------------------------------------- workers

    def register_worker(self, worker_id: str, pid: int) -> None:
        now = now_iso()
        with self._write_tx() as conn:
            conn.execute(
                """INSERT INTO workers (id, pid, host, status, started_at,
                                        last_heartbeat, stop_requested, jobs_processed)
                   VALUES (?, ?, ?, 'running', ?, ?, 0, 0)
                   ON CONFLICT(id) DO UPDATE SET
                       pid = excluded.pid, status = 'running',
                       started_at = excluded.started_at,
                       last_heartbeat = excluded.last_heartbeat,
                       stop_requested = 0, current_job_id = NULL""",
                (worker_id, pid, socket.gethostname(), now, now),
            )

    def heartbeat(self, worker_id: str) -> bool:
        """Refresh liveness; returns True if a stop has been requested."""
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE workers SET last_heartbeat = ? WHERE id = ?",
                (now_iso(), worker_id),
            )
            row = conn.execute(
                "SELECT stop_requested FROM workers WHERE id = ?", (worker_id,)
            ).fetchone()
        return bool(row["stop_requested"]) if row else False

    def set_worker_status(self, worker_id: str, status: str) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE workers SET status = ?, last_heartbeat = ? WHERE id = ?",
                (status, now_iso(), worker_id),
            )

    def request_stop(self, worker_ids: Iterable[str]) -> None:
        with self._write_tx() as conn:
            for worker_id in worker_ids:
                conn.execute(
                    "UPDATE workers SET stop_requested = 1, status = 'stopping' "
                    "WHERE id = ?",
                    (worker_id,),
                )

    def remove_worker(self, worker_id: str) -> None:
        with self._write_tx() as conn:
            conn.execute("DELETE FROM workers WHERE id = ?", (worker_id,))

    def list_workers(self) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM workers ORDER BY started_at ASC"
        ).fetchall()

    def live_workers(self) -> List[sqlite3.Row]:
        """Registered workers whose process still exists."""
        alive = []
        for row in self.list_workers():
            if process_alive(row["pid"]):
                alive.append(row)
        return alive

    def prune_dead_workers(self) -> List[str]:
        removed = []
        for row in self.list_workers():
            if not process_alive(row["pid"]):
                self.remove_worker(row["id"])
                removed.append(row["id"])
        return removed

    # ----------------------------------------------------------------- metrics

    def metrics(self) -> Dict[str, object]:
        row = self.conn.execute(
            """SELECT
                   COUNT(*) AS total,
                   SUM(CASE WHEN state = 'completed' THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN state = 'dead' THEN 1 ELSE 0 END) AS dead,
                   SUM(attempts) AS attempts,
                   AVG(CASE WHEN state = 'completed' THEN duration_ms END) AS avg_ms,
                   MAX(CASE WHEN state = 'completed' THEN duration_ms END) AS max_ms
               FROM jobs"""
        ).fetchone()
        total = row["total"] or 0
        completed = row["completed"] or 0
        dead = row["dead"] or 0
        finished = completed + dead
        return {
            "total_jobs": total,
            "total_attempts": row["attempts"] or 0,
            "success_rate": round(completed / finished * 100, 1) if finished else None,
            "avg_duration_ms": round(row["avg_ms"], 1) if row["avg_ms"] else None,
            "max_duration_ms": row["max_ms"],
        }


def process_alive(pid: int) -> bool:
    """Signal-0 liveness probe. Treats a permission error as 'alive'."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
