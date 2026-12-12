#!/usr/bin/env python3
"""Phase A - persistent job store, queue and recovery engine.

Holds the build-job state the rest of the platform needs: what is queued, what
a worker is currently holding, what failed and why, what may be retried, and
what has been given up on. Every operation is crash-safe and idempotent.

Storage choice, stated honestly
-------------------------------
The brief named PostgreSQL + Redis + Celery. Neither a database server nor a
broker can be started or exercised in this environment, so implementing
against them would have produced code that could never be run or tested here -
which the brief also forbids. This uses stdlib ``sqlite3`` instead: a real,
durable, transactional store that runs and is tested now. All SQL is confined
to this module behind a narrow method surface, so a PostgreSQL backend is a
drop-in replacement rather than a rewrite. See README.md for the exact
migration boundary.

The lease model (why there is no separate "worker crashed" path)
---------------------------------------------------------------
A worker does not *remove* a job; it *leases* it for a bounded time. A crashed
worker therefore needs no detection mechanism at all - its lease simply
expires and ``recover_expired_leases`` returns the job to the queue. This is
why ``claim`` writes ``lease_expires_at`` rather than just a status.

Concurrency is capped per application, not globally, so one app with a long
queue cannot starve the other ninety-nine.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
import sqlite3
import threading
import time
import uuid
from typing import Any, Iterable, Iterator, Sequence

LOG = logging.getLogger("orchestrator.jobstore")

SCHEMA_VERSION = 1

# Terminal states never transition again. Non-terminal states can.
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"
STATE_DEAD_LETTER = "dead_letter"
STATE_CANCELLED = "cancelled"

TERMINAL_STATES = frozenset({STATE_SUCCEEDED, STATE_DEAD_LETTER, STATE_CANCELLED})
ALL_STATES = frozenset({
    STATE_QUEUED, STATE_RUNNING, STATE_SUCCEEDED,
    STATE_FAILED, STATE_DEAD_LETTER, STATE_CANCELLED,
})

# Failure taxonomy. `recoverable` decides whether a retry is even attempted:
# retrying a permission error burns runner minutes to reach the same answer.
FAILURE_CATEGORIES: dict[str, bool] = {
    "infrastructure": True,     # runner died, network blip, 5xx from GitHub
    "dependency": True,         # transient pub/gradle resolution failure
    "timeout": True,            # job exceeded its budget
    "rate_limit": True,         # provider throttled us
    "configuration": False,     # the app's config is wrong; retrying cannot help
    "application": False,       # the app's own tests/code fail
    "signing": False,           # keystore or certificate is wrong/absent
    "credential": False,        # secret missing or unauthorised
    "store_rejected": False,    # provider refused the artefact
    "unknown": False,           # fail closed: never retry what we cannot classify
}

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_LEASE_SECONDS = 1800
DEFAULT_BASE_BACKOFF = 30
MAX_BACKOFF_SECONDS = 3600


class JobStoreError(Exception):
    """A misuse of the store, as opposed to a job that merely failed."""


def backoff_seconds(attempt: int, base: int = DEFAULT_BASE_BACKOFF) -> int:
    """Exponential backoff, capped.

    attempt is 1-based: the delay before attempt 2 is base, before attempt 3
    is 2*base, and so on. Capped so a long-lived failure cannot schedule a
    retry weeks away, which would look indistinguishable from a lost job.
    """
    if attempt < 1:
        raise JobStoreError(f"attempt must be >= 1, got {attempt}")
    return min(base * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)


_MIGRATIONS: list[tuple[int, Sequence[str]]] = [
    (1, (
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id                TEXT PRIMARY KEY,
            idempotency_key   TEXT NOT NULL UNIQUE,
            app_id            TEXT NOT NULL,
            repository        TEXT NOT NULL,
            sha               TEXT NOT NULL,
            ref               TEXT,
            platform          TEXT NOT NULL DEFAULT 'all',
            priority          INTEGER NOT NULL DEFAULT 100,
            state             TEXT NOT NULL,
            attempts          INTEGER NOT NULL DEFAULT 0,
            max_attempts      INTEGER NOT NULL DEFAULT 3,
            available_at      REAL NOT NULL,
            lease_owner       TEXT,
            lease_expires_at  REAL,
            failure_category  TEXT,
            failure_detail    TEXT,
            payload           TEXT NOT NULL DEFAULT '{}',
            created_at        REAL NOT NULL,
            updated_at        REAL NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_jobs_claimable ON jobs(state, available_at, priority)",
        "CREATE INDEX IF NOT EXISTS idx_jobs_app ON jobs(app_id, state)",
        "CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(state, lease_expires_at)",
        """
        CREATE TABLE IF NOT EXISTS job_events (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id    TEXT NOT NULL,
            at        REAL NOT NULL,
            kind      TEXT NOT NULL,
            detail    TEXT,
            FOREIGN KEY (job_id) REFERENCES jobs(id)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_events_job ON job_events(job_id, id)",
        """
        CREATE TABLE IF NOT EXISTS deliveries (
            delivery_id TEXT PRIMARY KEY,
            received_at REAL NOT NULL,
            event       TEXT,
            job_id      TEXT
        )
        """,
    )),
]


class JobStore:
    """Durable job queue. Safe for concurrent processes on one host."""

    def __init__(self, path: str | os.PathLike = ":memory:", clock=time.time):
        self._clock = clock
        self._path = str(path)
        if self._path != ":memory:":
            pathlib.Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False plus _lock: the worker heartbeats a lease from a
        # background thread while the build runs on the main one. Without this,
        # every heartbeat raises "SQLite objects created in a thread can only be
        # used in that same thread", the lease is never renewed, and any build
        # outliving its lease gets recovered and silently built twice. The lock
        # serialises access, which is what makes sharing the handle safe.
        self._conn = sqlite3.connect(self._path, timeout=30, isolation_level=None,
                                     check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        # WAL lets a reader (the dashboard) run while a writer commits.
        if self._path != ":memory:":
            with contextlib.suppress(sqlite3.DatabaseError):
                self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._migrate()

    # ---------------------------------------------------------------- schema

    def _migrate(self) -> None:
        cur = self._conn.execute("PRAGMA user_version")
        current = cur.fetchone()[0]
        for version, statements in _MIGRATIONS:
            if version <= current:
                continue
            with self._tx():
                for stmt in statements:
                    self._conn.execute(stmt)
                self._conn.execute(f"PRAGMA user_version={version}")
            LOG.info("applied migration %s", version)

    @property
    def schema_version(self) -> int:
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    @contextlib.contextmanager
    def _tx(self) -> Iterator[None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        self._conn.close()

    # ----------------------------------------------------------- enqueueing

    def enqueue(
        self,
        *,
        idempotency_key: str,
        app_id: str,
        repository: str,
        sha: str,
        ref: str | None = None,
        platform: str = "all",
        priority: int = 100,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        payload: dict[str, Any] | None = None,
        delivery_id: str | None = None,
    ) -> tuple[str, bool]:
        """Insert a job, or return the existing one for this idempotency key.

        Returns (job_id, created). `created` is False when the key was already
        present - which is what makes a webhook redelivery, a manual re-run and
        an event replay all safe to perform repeatedly.
        """
        if not idempotency_key:
            raise JobStoreError("idempotency_key is required")
        now = self._clock()
        job_id = str(uuid.uuid4())
        try:
            with self._tx():
                self._conn.execute(
                    "INSERT INTO jobs (id, idempotency_key, app_id, repository, sha, ref,"
                    " platform, priority, state, attempts, max_attempts, available_at,"
                    " payload, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?,?)",
                    (job_id, idempotency_key, app_id, repository, sha, ref, platform,
                     priority, STATE_QUEUED, max_attempts, now,
                     json.dumps(payload or {}), now, now),
                )
                self._event(job_id, "enqueued", f"priority={priority}")
                if delivery_id:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO deliveries (delivery_id, received_at, job_id)"
                        " VALUES (?,?,?)", (delivery_id, now, job_id))
            return job_id, True
        except sqlite3.IntegrityError:
            row = self._conn.execute(
                "SELECT id FROM jobs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if row is None:
                raise
            if delivery_id:
                with self._tx():
                    self._conn.execute(
                        "INSERT OR IGNORE INTO deliveries (delivery_id, received_at, job_id)"
                        " VALUES (?,?,?)", (delivery_id, now, row["id"]))
            return row["id"], False

    def delivery_seen(self, delivery_id: str) -> bool:
        if not delivery_id:
            return False
        return self._conn.execute(
            "SELECT 1 FROM deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone() is not None

    # -------------------------------------------------------------- claiming

    def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        platforms: Iterable[str] | None = None,
        max_per_app: int | None = None,
    ) -> dict[str, Any] | None:
        """Lease the highest-priority runnable job, or None.

        `platforms` lets a worker advertise what it can actually build: a Linux
        worker passing ("android","all") will never be handed an iOS job, which
        is how the platform avoids pretending Linux can sign an IPA.

        `max_per_app` caps how many jobs one app may hold concurrently.
        """
        now = self._clock()
        wanted = tuple(platforms) if platforms else None
        with self._tx():
            sql = ("SELECT * FROM jobs WHERE state=? AND available_at<=?")
            params: list[Any] = [STATE_QUEUED, now]
            if wanted:
                sql += " AND platform IN (%s)" % ",".join("?" * len(wanted))
                params.extend(wanted)
            sql += " ORDER BY priority ASC, created_at ASC"
            for row in self._conn.execute(sql, params).fetchall():
                if max_per_app is not None:
                    running = self._conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE app_id=? AND state=?",
                        (row["app_id"], STATE_RUNNING),
                    ).fetchone()[0]
                    if running >= max_per_app:
                        continue  # this app is at capacity; try the next job
                self._conn.execute(
                    "UPDATE jobs SET state=?, attempts=attempts+1, lease_owner=?,"
                    " lease_expires_at=?, updated_at=? WHERE id=? AND state=?",
                    (STATE_RUNNING, worker_id, now + lease_seconds, now,
                     row["id"], STATE_QUEUED),
                )
                if self._conn.total_changes:
                    self._event(row["id"], "claimed", f"worker={worker_id}")
                    return self.get(row["id"])
            return None

    def heartbeat(self, job_id: str, worker_id: str,
                  lease_seconds: int = DEFAULT_LEASE_SECONDS) -> bool:
        """Extend a lease. Only the holder may extend it."""
        now = self._clock()
        with self._tx():
            cur = self._conn.execute(
                "UPDATE jobs SET lease_expires_at=?, updated_at=?"
                " WHERE id=? AND lease_owner=? AND state=?",
                (now + lease_seconds, now, job_id, worker_id, STATE_RUNNING))
            return cur.rowcount > 0

    # ------------------------------------------------------------ completion

    def succeed(self, job_id: str, worker_id: str, detail: str = "") -> bool:
        now = self._clock()
        with self._tx():
            cur = self._conn.execute(
                "UPDATE jobs SET state=?, lease_owner=NULL, lease_expires_at=NULL,"
                " failure_category=NULL, failure_detail=NULL, updated_at=?"
                " WHERE id=? AND lease_owner=? AND state=?",
                (STATE_SUCCEEDED, now, job_id, worker_id, STATE_RUNNING))
            if cur.rowcount:
                self._event(job_id, "succeeded", detail)
                return True
            return False

    def fail(self, job_id: str, worker_id: str, *, category: str,
             detail: str = "", base_backoff: int = DEFAULT_BASE_BACKOFF) -> dict[str, Any]:
        """Record a failure and decide its next state.

        A job is re-queued only when its category is recoverable AND it has
        attempts left. Everything else goes straight to dead_letter, so an
        unrecoverable error is never retried and never silently dropped.
        """
        if category not in FAILURE_CATEGORIES:
            category = "unknown"
        now = self._clock()
        with self._tx():
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id=? AND lease_owner=? AND state=?",
                (job_id, worker_id, STATE_RUNNING)).fetchone()
            if row is None:
                return {"accepted": False}

            recoverable = FAILURE_CATEGORIES[category]
            exhausted = row["attempts"] >= row["max_attempts"]
            if recoverable and not exhausted:
                delay = backoff_seconds(row["attempts"], base_backoff)
                self._conn.execute(
                    "UPDATE jobs SET state=?, lease_owner=NULL, lease_expires_at=NULL,"
                    " available_at=?, failure_category=?, failure_detail=?, updated_at=?"
                    " WHERE id=?",
                    (STATE_QUEUED, now + delay, category, detail[:4000], now, job_id))
                self._event(job_id, "retry_scheduled",
                            f"category={category} attempt={row['attempts']} delay={delay}s")
                return {"accepted": True, "state": STATE_QUEUED, "retry_in": delay,
                        "attempts": row["attempts"]}

            reason = "attempts_exhausted" if recoverable else "unrecoverable"
            self._conn.execute(
                "UPDATE jobs SET state=?, lease_owner=NULL, lease_expires_at=NULL,"
                " failure_category=?, failure_detail=?, updated_at=? WHERE id=?",
                (STATE_DEAD_LETTER, category, detail[:4000], now, job_id))
            self._event(job_id, "dead_lettered", f"category={category} reason={reason}")
            return {"accepted": True, "state": STATE_DEAD_LETTER, "reason": reason,
                    "attempts": row["attempts"]}

    def cancel(self, job_id: str, detail: str = "") -> bool:
        """Cancel a job that has not reached a terminal state."""
        now = self._clock()
        with self._tx():
            cur = self._conn.execute(
                "UPDATE jobs SET state=?, lease_owner=NULL, lease_expires_at=NULL,"
                " updated_at=? WHERE id=? AND state NOT IN (?,?,?)",
                (STATE_CANCELLED, now, job_id,
                 STATE_SUCCEEDED, STATE_DEAD_LETTER, STATE_CANCELLED))
            if cur.rowcount:
                self._event(job_id, "cancelled", detail)
                return True
            return False

    # -------------------------------------------------------------- recovery

    def recover_expired_leases(self) -> list[str]:
        """Return jobs whose worker vanished to the queue.

        This is the whole crashed-worker story: no health check, no reaper
        process watching PIDs. A worker that dies stops renewing its lease,
        the lease expires, and the job becomes claimable again. Attempts are
        NOT incremented here - the increment happened at claim time, so a
        crash still counts against max_attempts and cannot loop forever.
        """
        now = self._clock()
        recovered: list[str] = []
        with self._tx():
            rows = self._conn.execute(
                "SELECT id, lease_owner, attempts, max_attempts FROM jobs"
                " WHERE state=? AND lease_expires_at IS NOT NULL AND lease_expires_at<?",
                (STATE_RUNNING, now)).fetchall()
            for row in rows:
                if row["attempts"] >= row["max_attempts"]:
                    self._conn.execute(
                        "UPDATE jobs SET state=?, lease_owner=NULL, lease_expires_at=NULL,"
                        " failure_category=?, failure_detail=?, updated_at=? WHERE id=?",
                        (STATE_DEAD_LETTER, "infrastructure",
                         "worker lease expired and attempts exhausted", now, row["id"]))
                    self._event(row["id"], "dead_lettered", "lease_expired_exhausted")
                else:
                    self._conn.execute(
                        "UPDATE jobs SET state=?, lease_owner=NULL, lease_expires_at=NULL,"
                        " available_at=?, failure_category=?, failure_detail=?, updated_at=?"
                        " WHERE id=?",
                        (STATE_QUEUED, now, "infrastructure",
                         f"worker {row['lease_owner']} lease expired", now, row["id"]))
                    self._event(row["id"], "lease_recovered", f"worker={row['lease_owner']}")
                recovered.append(row["id"])
        return recovered

    def replay_dead_letter(self, job_id: str, *, extra_attempts: int = 1) -> bool:
        """Deliberately re-queue a dead-lettered job.

        Grants extra attempts rather than resetting the counter, so the audit
        trail of how many times this job has actually run is never lost.
        """
        now = self._clock()
        with self._tx():
            cur = self._conn.execute(
                "UPDATE jobs SET state=?, available_at=?, max_attempts=attempts+?,"
                " updated_at=? WHERE id=? AND state=?",
                (STATE_QUEUED, now, max(1, extra_attempts), now, job_id, STATE_DEAD_LETTER))
            if cur.rowcount:
                self._event(job_id, "replayed", f"extra_attempts={extra_attempts}")
                return True
            return False

    # ----------------------------------------------------------- reads / API

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        job = dict(row)
        job["payload"] = json.loads(job["payload"] or "{}")
        return job

    def by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT id FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
        return self.get(row["id"]) if row else None

    def list_jobs(self, *, state: str | None = None, app_id: str | None = None,
                  limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        if state is not None and state not in ALL_STATES:
            raise JobStoreError(f"unknown state {state!r}")
        sql = "SELECT * FROM jobs"
        clauses, params = [], []
        if state:
            clauses.append("state=?"); params.append(state)
        if app_id:
            clauses.append("app_id=?"); params.append(app_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        out = []
        for row in self._conn.execute(sql, params).fetchall():
            job = dict(row)
            job["payload"] = json.loads(job["payload"] or "{}")
            out.append(job)
        return out

    def history(self, job_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT at, kind, detail FROM job_events WHERE job_id=? ORDER BY id",
            (job_id,)).fetchall()]

    def stats(self) -> dict[str, int]:
        """Counts by state - the dashboard's primary read."""
        counts = {s: 0 for s in sorted(ALL_STATES)}
        for row in self._conn.execute(
                "SELECT state, COUNT(*) AS n FROM jobs GROUP BY state").fetchall():
            counts[row["state"]] = row["n"]
        counts["total"] = sum(v for k, v in counts.items() if k in ALL_STATES)
        return counts

    def _event(self, job_id: str, kind: str, detail: str = "") -> None:
        self._conn.execute(
            "INSERT INTO job_events (job_id, at, kind, detail) VALUES (?,?,?,?)",
            (job_id, self._clock(), kind, (detail or "")[:4000]))
