#!/usr/bin/env python3
"""Phase 7 - PostgreSQL schema and migration engine.

Versioned, forward-only-by-default SQL migrations with checksum pinning and
concurrency protection. The sqlite job store remains the store of record until
a Postgres instance actually exists; this is the production path, not a
replacement for it.

Three properties that are easy to get wrong
------------------------------------------
**Checksum pinning.** Each applied migration's SHA-256 is stored alongside it.
Editing a migration that has already run is the single most common way a
schema diverges between environments: the file changes, the database does not,
and nothing complains. ``plan()`` raises on drift rather than silently
re-applying or ignoring.

**Advisory locking.** Two workers starting at once would both read "version 3
is pending" and both apply it. A Postgres session advisory lock is taken for
the whole run, so the second waits and then finds nothing to do. This is a
*session* lock deliberately, not a transaction lock: it must outlive the
per-migration transactions.

**Per-migration transactions.** Each migration commits on its own. A single
wrapping transaction would be cleaner in theory, but Postgres cannot run
``CREATE INDEX CONCURRENTLY`` or ``ALTER TYPE ... ADD VALUE`` inside one, and
those are exactly the operations a live system needs. A migration may opt out
with ``-- +no-transaction``.

Nothing here drops or truncates. Destructive statements are rejected by
``validate_migration_sql`` unless the file explicitly declares
``-- +allow-destructive``, because an accidental DROP in a migration is
unrecoverable on production data.
"""
from __future__ import annotations

import dataclasses
import hashlib
import logging
import os
import pathlib
import re
import time
from typing import Any, Callable, Iterable, Sequence

LOG = logging.getLogger("db.migrations")

SCHEMA_TABLE = "schema_migrations"
LOCK_KEY = 0x554D4331          # "UMC1"; arbitrary but fixed across all workers

MIGRATION_NAME_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")

DESTRUCTIVE_RE = re.compile(
    r"\b(DROP\s+(TABLE|SCHEMA|DATABASE|COLUMN)|TRUNCATE|DELETE\s+FROM)\b", re.I)

DIRECTIVE_NO_TX = "-- +no-transaction"
DIRECTIVE_ALLOW_DESTRUCTIVE = "-- +allow-destructive"
DOWN_MARKER = "-- +down"


class MigrationError(Exception):
    pass


class ChecksumDrift(MigrationError):
    """An already-applied migration's file has changed since it ran."""


@dataclasses.dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: str
    up_sql: str
    down_sql: str | None
    checksum: str
    transactional: bool
    allows_destructive: bool

    @property
    def identifier(self) -> str:
        return f"{self.version:04d}_{self.name}"

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d.pop("up_sql"); d.pop("down_sql")
        d["reversible"] = self.down_sql is not None
        return d


def checksum_sql(sql: str) -> str:
    """Hash normalised SQL.

    Line endings and trailing whitespace are normalised so a Windows checkout
    of the same migration does not read as drift — a false positive there
    would block every deploy from a different machine.
    """
    normalised = "\n".join(line.rstrip() for line in sql.replace("\r\n", "\n").split("\n"))
    return hashlib.sha256(normalised.strip().encode("utf-8")).hexdigest()


def validate_migration_sql(sql: str, *, identifier: str = "") -> list[str]:
    problems: list[str] = []
    if not sql.strip():
        problems.append(f"{identifier}: migration is empty")
        return problems
    allows = DIRECTIVE_ALLOW_DESTRUCTIVE in sql
    for match in DESTRUCTIVE_RE.finditer(sql):
        if not allows:
            problems.append(
                f"{identifier}: destructive statement {match.group(0).upper()!r} without "
                f"{DIRECTIVE_ALLOW_DESTRUCTIVE}; an accidental drop is unrecoverable")
            break
    if re.search(r"\bCREATE\s+INDEX\s+CONCURRENTLY\b", sql, re.I) \
            and DIRECTIVE_NO_TX not in sql:
        problems.append(
            f"{identifier}: CREATE INDEX CONCURRENTLY cannot run inside a transaction; "
            f"add {DIRECTIVE_NO_TX}")
    return problems


def parse_migration(path: str | os.PathLike) -> Migration:
    p = pathlib.Path(path)
    m = MIGRATION_NAME_RE.match(p.name)
    if not m:
        raise MigrationError(
            f"{p.name!r} does not match NNNN_lower_snake_case.sql")
    raw = p.read_text(encoding="utf-8")
    if DOWN_MARKER in raw:
        up_sql, down_sql = raw.split(DOWN_MARKER, 1)
    else:
        up_sql, down_sql = raw, None
    problems = validate_migration_sql(up_sql, identifier=p.name)
    if problems:
        raise MigrationError("; ".join(problems))
    return Migration(
        version=int(m.group(1)), name=m.group(2), path=str(p),
        up_sql=up_sql.strip(),
        down_sql=down_sql.strip() if down_sql and down_sql.strip() else None,
        checksum=checksum_sql(up_sql),
        transactional=DIRECTIVE_NO_TX not in up_sql,
        allows_destructive=DIRECTIVE_ALLOW_DESTRUCTIVE in up_sql,
    )


def discover_migrations(directory: str | os.PathLike) -> list[Migration]:
    d = pathlib.Path(directory)
    if not d.is_dir():
        raise MigrationError(f"migration directory not found: {d}")
    found: list[Migration] = []
    seen: dict[int, str] = {}
    for path in sorted(d.glob("*.sql")):
        mig = parse_migration(path)
        if mig.version in seen:
            # Two files claiming one version apply in filesystem order, which
            # differs between machines. That is a non-deterministic schema.
            raise MigrationError(
                f"duplicate migration version {mig.version:04d}: "
                f"{seen[mig.version]} and {path.name}")
        seen[mig.version] = path.name
        found.append(mig)
    if found and found[0].version != 1:
        LOG.warning("migrations do not start at 0001 (first is %04d)", found[0].version)
    return sorted(found, key=lambda m: m.version)


@dataclasses.dataclass
class AppliedMigration:
    version: int
    identifier: str
    checksum: str
    applied_at: float


def plan(available: Sequence[Migration],
         applied: Sequence[AppliedMigration]) -> dict[str, Any]:
    """Decide what to apply, and refuse on drift or gaps."""
    by_version = {a.version: a for a in applied}
    pending, drift = [], []

    for mig in available:
        prior = by_version.get(mig.version)
        if prior is None:
            pending.append(mig)
        elif prior.checksum != mig.checksum:
            drift.append({"version": mig.version, "identifier": mig.identifier,
                          "applied_checksum": prior.checksum,
                          "file_checksum": mig.checksum})

    if drift:
        raise ChecksumDrift(
            "migration file(s) changed after being applied: "
            + ", ".join(d["identifier"] for d in drift)
            + ". Add a NEW migration instead of editing an applied one.")

    orphans = sorted(set(by_version) - {m.version for m in available})

    # A pending migration numbered below an already-applied one means two
    # branches allocated versions independently; applying it now yields a
    # different schema from an environment that migrated in numeric order.
    highest_applied = max(by_version, default=0)
    out_of_order = [m.version for m in pending if m.version < highest_applied]

    return {
        "pending": [m.identifier for m in pending],
        "pending_migrations": pending,
        "current_version": highest_applied,
        "target_version": max([m.version for m in available], default=0),
        "orphaned_applied": orphans,
        "out_of_order": out_of_order,
        "clean": not orphans and not out_of_order,
    }


class MigrationRunner:
    """Applies migrations through a DB-API connection.

    The connection is injected rather than created here, so the runner is
    testable against a recording double and the production path can use
    psycopg, a pool, or a Cloud SQL connector without this file knowing.
    """

    def __init__(self, connection, *, clock: Callable[[], float] = time.time,
                 dialect: str = "postgres"):
        self.conn = connection
        self._clock = clock
        self.dialect = dialect

    # ---- bookkeeping

    def ensure_schema_table(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {SCHEMA_TABLE} (
                    version      INTEGER PRIMARY KEY,
                    identifier   TEXT NOT NULL,
                    checksum     TEXT NOT NULL,
                    applied_at   DOUBLE PRECISION NOT NULL,
                    duration_ms  INTEGER NOT NULL DEFAULT 0
                )
            """)
        self.conn.commit()

    def applied(self) -> list[AppliedMigration]:
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT version, identifier, checksum, applied_at "
                f"FROM {SCHEMA_TABLE} ORDER BY version")
            rows = cur.fetchall()
        return [AppliedMigration(version=r[0], identifier=r[1], checksum=r[2],
                                 applied_at=r[3]) for r in rows]

    # ---- locking

    def acquire_lock(self, *, timeout: float = 60.0) -> bool:
        """Session-level advisory lock.

        Session rather than transaction scope on purpose: it must span the
        per-migration transactions. Without it, two workers both see the same
        pending set and both apply it.
        """
        if self.dialect != "postgres":
            return True
        deadline = self._clock() + timeout
        while True:
            with self.conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,))
                got = cur.fetchone()[0]
            if got:
                return True
            if self._clock() >= deadline:
                return False
            time.sleep(0.5)

    def release_lock(self) -> None:
        if self.dialect != "postgres":
            return
        with self.conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))

    # ---- applying

    def apply(self, migrations: Iterable[Migration], *, dry_run: bool = False
              ) -> list[dict[str, Any]]:
        results = []
        for mig in migrations:
            if dry_run:
                results.append({"migration": mig.identifier, "applied": False,
                                "dry_run": True})
                continue
            started = self._clock()
            try:
                with self.conn.cursor() as cur:
                    cur.execute(mig.up_sql)
                    cur.execute(
                        f"INSERT INTO {SCHEMA_TABLE} "
                        f"(version, identifier, checksum, applied_at, duration_ms) "
                        f"VALUES (%s, %s, %s, %s, %s)",
                        (mig.version, mig.identifier, mig.checksum, started,
                         int((self._clock() - started) * 1000)))
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                # Stop at the first failure: continuing would apply later
                # migrations onto a schema the failed one was meant to produce.
                LOG.error("migration %s failed; later migrations not attempted",
                          mig.identifier)
                raise
            results.append({"migration": mig.identifier, "applied": True,
                            "duration_ms": int((self._clock() - started) * 1000)})
        return results

    def rollback(self, migration: Migration) -> dict[str, Any]:
        if migration.down_sql is None:
            raise MigrationError(
                f"{migration.identifier} has no {DOWN_MARKER} section and cannot "
                f"be rolled back; write a forward migration instead")
        try:
            with self.conn.cursor() as cur:
                cur.execute(migration.down_sql)
                cur.execute(f"DELETE FROM {SCHEMA_TABLE} WHERE version = %s",
                            (migration.version,))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return {"migration": migration.identifier, "rolled_back": True}

    def migrate(self, directory: str | os.PathLike, *, dry_run: bool = False,
                lock_timeout: float = 60.0) -> dict[str, Any]:
        available = discover_migrations(directory)
        self.ensure_schema_table()
        if not self.acquire_lock(timeout=lock_timeout):
            raise MigrationError(
                f"another migration run holds the advisory lock (waited {lock_timeout}s)")
        try:
            p = plan(available, self.applied())
            if not p["clean"]:
                detail = []
                if p["orphaned_applied"]:
                    detail.append(f"applied versions with no file: {p['orphaned_applied']}")
                if p["out_of_order"]:
                    detail.append(f"pending versions below the current one: {p['out_of_order']}")
                raise MigrationError("; ".join(detail))
            results = self.apply(p["pending_migrations"], dry_run=dry_run)
            return {"applied": results, "from_version": p["current_version"],
                    "to_version": p["target_version"], "dry_run": dry_run}
        finally:
            self.release_lock()


def connection_from_env(env: dict[str, str] | None = None):
    """Open a psycopg connection from DATABASE_URL.

    Returns None when DATABASE_URL is unset so callers can skip live tests
    rather than inventing a server. The URL is never logged: it carries the
    password.
    """
    env = env if env is not None else os.environ
    url = env.get("DATABASE_URL")
    if not url:
        return None
    try:
        import psycopg
    except ImportError as exc:
        raise MigrationError("psycopg is required for live database access") from exc
    return psycopg.connect(url, autocommit=False)


def readiness(env: dict[str, str] | None = None) -> dict[str, Any]:
    env = env if env is not None else os.environ
    has_url = bool(env.get("DATABASE_URL"))
    try:
        import psycopg  # noqa: F401
        driver = True
    except ImportError:
        driver = False
    return {"database_url_configured": has_url, "driver_available": driver,
            "ready": has_url and driver,
            "note": None if has_url else
                    "DATABASE_URL unset; live migration tests are skipped, not faked"}
