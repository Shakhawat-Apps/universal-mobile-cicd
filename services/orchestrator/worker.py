#!/usr/bin/env python3
"""Phase D - build worker agent.

Claims jobs from the JobStore, runs the build, classifies what happened, stores
artifacts, and reports the outcome. This is the component that makes the queue
mean something; before it, jobs accumulated with nothing to consume them.

Two parts worth reading before changing anything:

Platform capability detection
-----------------------------
``detect_capabilities`` reports what this host can *actually* build, and the
worker only claims jobs matching it. A Linux or Windows host never advertises
"ios", so an iOS job is left queued for a macOS worker rather than being
claimed and failed. This is the mechanism behind "do not pretend a Linux
runner can produce a signed IPA" - it is enforced at claim time, not
discovered at build time.

Failure classification
----------------------
``classify_failure`` maps real tool output onto the JobStore's taxonomy, which
decides whether a retry is even attempted. Getting this wrong is expensive in
both directions: classifying a missing keystore as "infrastructure" burns three
runner slots to reach the same error, while classifying a network blip as
"application" discards a build that would have succeeded on retry. Order
matters - the most specific signatures are tested first, and anything
unmatched falls through to "unknown", which the store treats as
non-recoverable. Failing closed is deliberate.
"""
from __future__ import annotations

import logging
import os
import pathlib
import platform
import re
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Callable, Iterable, Sequence

LOG = logging.getLogger("orchestrator.worker")

DEFAULT_LEASE_SECONDS = 1800
HEARTBEAT_INTERVAL = 60
DEFAULT_BUILD_TIMEOUT = 3600

# Ordered most-specific-first. Each entry is (category, compiled pattern).
# Patterns are matched against combined stdout+stderr, case-insensitively.
_FAILURE_SIGNATURES: list[tuple[str, re.Pattern[str]]] = [
    # Signing must precede the generic gradle/build patterns: a keystore
    # failure surfaces as a Gradle error, and "build" would swallow it.
    ("signing", re.compile(
        r"keystore (file )?(not found|was tampered|password)|"
        r"failed to read key |"
        r"no matching provisioning profile|"
        r"code ?sign(ing)? (error|failed)|"
        r"no signing certificate|"
        r"android_keystore|"
        r"requires genuine release signing", re.I)),
    ("credential", re.compile(
        r"permission_denied|permission denied by|"
        r"401 unauthorized|403 forbidden|"
        r"invalid_grant|invalid credentials|"
        r"could not load the default credentials|"
        r"secret .* is (not set|missing)", re.I)),
    ("rate_limit", re.compile(
        r"rate limit exceeded|429 too many requests|"
        r"api rate limit|quota exceeded", re.I)),
    ("dependency", re.compile(
        r"could not resolve|failed to resolve:|"
        r"version solving failed|"
        r"because .* depends on|"
        r"could not find (method|artifact)|"
        r"pod install.*(failed|error)|"
        r"could not download", re.I)),
    ("timeout", re.compile(
        r"\btimed out\b|\btimeout\b|deadline exceeded", re.I)),
    ("infrastructure", re.compile(
        r"connection (refused|reset|timed out)|"
        r"temporary failure in name resolution|"
        r"network is unreachable|"
        r"no space left on device|"
        r"502 bad gateway|503 service unavailable|"
        r"runner (lost|disconnected)|killed", re.I)),
    ("configuration", re.compile(
        r"no pubspec\.yaml|pubspec\.yaml not found|"
        r"is not a valid (flutter|dart) project|"
        r"invalid (configuration|cicd\.yml)|"
        r"applicationid .* does not match|"
        r"target of uri doesn't exist", re.I)),
    ("application", re.compile(
        r"some tests failed|\btests? failed\b|"
        r"analyzer found|\d+ issues? found|"
        r"not dart-format-clean|"
        r"compilation (error|failed)|"
        r"error: ", re.I)),
]


def classify_failure(output: str, exit_code: int | None = None) -> str:
    """Map tool output onto the JobStore failure taxonomy."""
    text = output or ""
    for category, pattern in _FAILURE_SIGNATURES:
        if pattern.search(text):
            return category
    if exit_code == 124:  # GNU timeout's conventional exit status
        return "timeout"
    return "unknown"


def detect_capabilities(
    *,
    system: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Platforms this host can genuinely build.

    Injectable so the decision table is testable without a Flutter install.
    "all" is advertised whenever anything is buildable, because a job with
    platform="all" means "whatever this app targets" rather than a specific OS.
    """
    env = env if env is not None else os.environ
    system = (system or platform.system()).lower()
    caps: list[str] = []

    has_flutter = bool(which("flutter"))
    has_java = bool(which("java")) or bool(env.get("JAVA_HOME"))
    if has_flutter and has_java:
        caps.append("android")

    # A signed IPA needs Xcode's toolchain, which exists only on macOS. No
    # amount of Flutter on Linux substitutes for it.
    if system == "darwin" and has_flutter and which("xcodebuild"):
        caps.append("ios")

    if has_flutter:
        caps.append("web")

    if caps:
        caps.append("all")
    return caps


class BuildResult:
    __slots__ = ("exit_code", "output", "artifacts", "duration_seconds")

    def __init__(self, exit_code: int, output: str,
                 artifacts: Sequence[str] = (), duration_seconds: float = 0.0):
        self.exit_code = exit_code
        self.output = output
        self.artifacts = list(artifacts)
        self.duration_seconds = duration_seconds

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def run_build(
    command: Sequence[str],
    *,
    cwd: str | os.PathLike,
    timeout: int = DEFAULT_BUILD_TIMEOUT,
    env: dict[str, str] | None = None,
    clock=time.monotonic,
) -> BuildResult:
    """Execute a build command, capturing combined output.

    Never shell=True: build inputs include repository names and refs that
    arrive from webhook payloads, and a shell would make those injectable.
    """
    started = clock()
    try:
        proc = subprocess.run(
            list(command), cwd=str(cwd), timeout=timeout,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=env, text=True, errors="replace", check=False,
        )
        return BuildResult(proc.returncode, proc.stdout or "",
                           duration_seconds=clock() - started)
    except subprocess.TimeoutExpired as exc:
        partial = exc.output or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", "replace")
        return BuildResult(124, f"{partial}\n::error::build timed out after {timeout}s",
                           duration_seconds=clock() - started)
    except FileNotFoundError as exc:
        return BuildResult(127, f"::error::command not found: {exc}",
                           duration_seconds=clock() - started)


class Heartbeat:
    """Renews a job lease on a background thread for the life of a build.

    Without this, any build longer than the lease would have its job recovered
    and re-queued while it was still running, producing a duplicate build.
    """

    def __init__(self, store, job_id: str, worker_id: str,
                 interval: float = HEARTBEAT_INTERVAL,
                 lease_seconds: int = DEFAULT_LEASE_SECONDS):
        self._store = store
        self._job_id = job_id
        self._worker_id = worker_id
        self._interval = interval
        self._lease = lease_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.beats = 0

    def __enter__(self) -> "Heartbeat":
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        return False

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                if self._store.heartbeat(self._job_id, self._worker_id, self._lease):
                    self.beats += 1
                else:
                    # Lease lost (recovered elsewhere, or job cancelled). Stop
                    # renewing; the build itself is reported on as usual and
                    # the store will reject a stale completion.
                    LOG.warning("lease lost for job %s; heartbeat stopping", self._job_id)
                    return
            except Exception as exc:  # never let a heartbeat kill the worker
                LOG.warning("heartbeat error: %s", exc)


class Worker:
    """Claim-execute-report loop."""

    def __init__(
        self,
        store,
        *,
        worker_id: str | None = None,
        capabilities: Iterable[str] | None = None,
        artifact_store=None,
        build_command_factory: Callable[[dict[str, Any], pathlib.Path], Sequence[str]] | None = None,
        workspace_root: str | os.PathLike | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        max_per_app: int | None = 2,
        build_timeout: int = DEFAULT_BUILD_TIMEOUT,
        heartbeat_interval: float = HEARTBEAT_INTERVAL,
    ):
        self.store = store
        self.worker_id = worker_id or f"{platform.node()}-{uuid.uuid4().hex[:8]}"
        self.capabilities = list(capabilities) if capabilities is not None else detect_capabilities()
        self.artifact_store = artifact_store
        self.build_command_factory = build_command_factory
        self.workspace_root = pathlib.Path(workspace_root or
                                           pathlib.Path.cwd() / ".worker-workspace")
        self.lease_seconds = lease_seconds
        self.max_per_app = max_per_app
        self.build_timeout = build_timeout
        self.heartbeat_interval = heartbeat_interval
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def claim_one(self) -> dict[str, Any] | None:
        if not self.capabilities:
            LOG.error("worker advertises no buildable platforms; refusing to claim")
            return None
        return self.store.claim(
            self.worker_id,
            lease_seconds=self.lease_seconds,
            platforms=self.capabilities,
            max_per_app=self.max_per_app,
        )

    def run_once(self) -> dict[str, Any] | None:
        """Claim and process at most one job. Returns an outcome, or None when
        the queue had nothing for this worker."""
        job = self.claim_one()
        if job is None:
            return None
        return self.process(job)

    def process(self, job: dict[str, Any]) -> dict[str, Any]:
        job_id = job["id"]
        workspace = self.workspace_root / job_id
        workspace.mkdir(parents=True, exist_ok=True)
        try:
            if self.build_command_factory is None:
                # No builder wired in. Report it as a configuration failure
                # rather than a success -- a worker that cannot build must
                # never mark a job succeeded.
                self.store.fail(job_id, self.worker_id, category="configuration",
                                detail="worker has no build_command_factory configured")
                return {"job_id": job_id, "state": "failed", "category": "configuration"}

            command = self.build_command_factory(job, workspace)
            with Heartbeat(self.store, job_id, self.worker_id,
                           interval=self.heartbeat_interval,
                           lease_seconds=self.lease_seconds):
                result = run_build(command, cwd=workspace, timeout=self.build_timeout)

            stored = self._store_artifacts(job, workspace, result)

            if result.ok:
                detail = f"artifacts={len(stored)} duration={result.duration_seconds:.1f}s"
                if self.store.succeed(job_id, self.worker_id, detail):
                    return {"job_id": job_id, "state": "succeeded",
                            "artifacts": [r.key for r in stored],
                            "duration_seconds": result.duration_seconds}
                # Completion refused: the lease was lost mid-build.
                return {"job_id": job_id, "state": "stale", "artifacts": [r.key for r in stored]}

            category = classify_failure(result.output, result.exit_code)
            outcome = self.store.fail(job_id, self.worker_id, category=category,
                                      detail=self._tail(result.output))
            return {"job_id": job_id, "state": outcome.get("state", "failed"),
                    "category": category, "retry_in": outcome.get("retry_in"),
                    "artifacts": [r.key for r in stored]}
        except Exception as exc:  # a worker bug must not lose the job silently
            LOG.exception("worker error on job %s", job_id)
            self.store.fail(job_id, self.worker_id, category="infrastructure",
                            detail=f"worker exception: {type(exc).__name__}: {exc}"[:2000])
            return {"job_id": job_id, "state": "failed", "category": "infrastructure"}
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    def _store_artifacts(self, job: dict[str, Any], workspace: pathlib.Path,
                         result: BuildResult) -> list[Any]:
        """Store whatever the build produced.

        Runs for failed builds too: a failing build's log is often the only
        evidence of why, so discarding artifacts on failure would destroy the
        thing a human most needs.
        """
        if self.artifact_store is None:
            return []
        stored = []
        log_path = workspace / "build.log"
        try:
            log_path.write_text(result.output or "", encoding="utf-8")
        except OSError:
            log_path = None

        candidates: list[pathlib.Path] = []
        if log_path is not None:
            candidates.append(log_path)
        for pattern in ("**/*.aab", "**/*.apk", "**/*.ipa"):
            candidates.extend(sorted(workspace.glob(pattern)))

        for path in candidates:
            if not path.is_file():
                continue
            try:
                stored.append(self.artifact_store.store(
                    app_id=job["app_id"], sha=job["sha"], job_id=job["id"], source=path))
            except Exception as exc:
                LOG.warning("failed to store artifact %s: %s", path.name, exc)
        return stored

    @staticmethod
    def _tail(output: str, limit: int = 3000) -> str:
        text = output or ""
        return text[-limit:] if len(text) > limit else text

    def run_forever(self, idle_sleep: float = 5.0, recover_every: float = 60.0) -> None:
        """Main loop: recover abandoned leases, then claim and process."""
        last_recover = 0.0
        LOG.info("worker %s starting, capabilities=%s", self.worker_id, self.capabilities)
        while not self._stop.is_set():
            now = time.monotonic()
            if now - last_recover >= recover_every:
                try:
                    recovered = self.store.recover_expired_leases()
                    if recovered:
                        LOG.info("recovered %d abandoned job(s)", len(recovered))
                except Exception as exc:
                    LOG.warning("lease recovery failed: %s", exc)
                last_recover = now
            try:
                outcome = self.run_once()
            except Exception as exc:
                LOG.exception("unhandled error in worker loop: %s", exc)
                outcome = None
            if outcome is None:
                self._stop.wait(idle_sleep)
        LOG.info("worker %s stopped", self.worker_id)
