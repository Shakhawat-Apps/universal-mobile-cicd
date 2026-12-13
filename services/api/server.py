#!/usr/bin/env python3
"""Phases G + H - management API and security controls.

Exposes the orchestrator's state over HTTP: registered apps, the build queue,
job detail and history, artifacts, credential readiness, and system health.
The job store and artifact store already hold this data; before this nothing
could read it.

Security is not bolted on afterwards - every mutating route requires an admin
token, every route is rate limited per credential, and every request is
written to an audit log. Four properties worth stating because getting any of
them wrong is the whole point of the module:

* Tokens are compared with ``hmac.compare_digest``, never ``==``. A plain
  equality test on a secret leaks its prefix through timing.
* Role separation is enforced at dispatch, not inside handlers. A read token
  cannot reach a mutating route at all, so forgetting a check inside a new
  handler cannot silently create a privilege hole.
* The audit log records the token's ROLE and a short fingerprint, never the
  token. A log that quotes credentials is a credential store.
* Responses are built from an explicit field allowlist. ``failure_detail``
  can contain build output, which can contain a leaked secret, so it is
  redacted on the way out rather than trusted.

Stdlib only, matching the webhook receiver: see the recorded decision on why
this platform avoids a web framework for small HTTP surfaces.

Run:
    API_READ_TOKEN=... API_ADMIN_TOKEN=... JOBSTORE_PATH=var/jobs.db \\
    python services/api/server.py
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import json
import logging
import os
import pathlib
import re
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

LOG = logging.getLogger("api")
AUDIT = logging.getLogger("api.audit")

ROLE_READ = "read"
ROLE_ADMIN = "admin"
ROLE_ANON = "anonymous"

# Fields safe to return. Anything not listed is withheld by construction, so
# adding a column to the jobs table cannot accidentally publish it.
JOB_PUBLIC_FIELDS = (
    "id", "app_id", "repository", "sha", "ref", "platform", "priority",
    "state", "attempts", "max_attempts", "available_at", "lease_owner",
    "lease_expires_at", "failure_category", "created_at", "updated_at",
)

_SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{10,}"),
    re.compile(r"ghs_[A-Za-z0-9]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\b\s*[:=]\s*\S+"),
)

# Canonical credential names, mirroring the per-provider grouping used by
# bootstrap.ps1 and the final checklist. Readiness reports NAMES and booleans
# only; a value is never read, let alone returned.
CREDENTIAL_GROUPS: dict[str, tuple[str, ...]] = {
    "github_app": ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY_PATH", "WEBHOOK_SECRET"),
    "github_api": ("PLATFORM_REPO_TOKEN", "APP_REPO_TOKEN"),
    "android_signing": ("ANDROID_KEYSTORE_BASE64", "ANDROID_KEYSTORE_PASSWORD",
                        "ANDROID_KEY_ALIAS", "ANDROID_KEY_PASSWORD"),
    "google_play": ("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON",),
    "firebase": ("FIREBASE_SERVICE_ACCOUNT_JSON",),
    "apple": ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_CONTENT_BASE64",
              "IOS_DISTRIBUTION_CERTIFICATE_BASE64",
              "IOS_DISTRIBUTION_CERTIFICATE_PASSWORD",
              "IOS_PROVISIONING_PROFILE_BASE64"),
    "samsung": ("SAMSUNG_SERVICE_ACCOUNT_ID", "SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY",
                "SAMSUNG_SELLER_ID"),
    "amazon": ("AMAZON_CLIENT_ID", "AMAZON_CLIENT_SECRET"),
    "huawei": ("HUAWEI_CLIENT_ID", "HUAWEI_CLIENT_SECRET"),
}


def redact(text: Any) -> Any:
    if not isinstance(text, str):
        return text
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def fingerprint(token: str) -> str:
    """Short, non-reversible handle for a credential, for audit correlation."""
    if not token:
        return "none"
    return hashlib.sha256(token.encode()).hexdigest()[:8]


class RateLimiter:
    """Fixed-window limiter, keyed per credential fingerprint.

    Keyed on the credential rather than the IP: behind a reverse proxy every
    request shares a source address, so IP keying would either throttle all
    callers together or do nothing at all.
    """

    def __init__(self, limit: int = 120, window_seconds: float = 60.0,
                 clock=time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self._clock = clock
        self._hits: dict[str, collections.deque[float]] = collections.defaultdict(
            collections.deque)

    def allow(self, key: str) -> bool:
        now = self._clock()
        bucket = self._hits[key]
        cutoff = now - self.window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return False
        bucket.append(now)
        return True

    def remaining(self, key: str) -> int:
        return max(0, self.limit - len(self._hits.get(key, ())))


class Auth:
    """Bearer-token authentication with two roles."""

    def __init__(self, read_token: str = "", admin_token: str = ""):
        self.read_token = read_token
        self.admin_token = admin_token

    @property
    def configured(self) -> bool:
        return bool(self.read_token or self.admin_token)

    def role_for(self, header: str | None) -> str:
        """Resolve a role from an Authorization header.

        An admin token also grants read, so a single operator credential works
        everywhere. An unconfigured token never matches: if ADMIN is unset,
        presenting an empty bearer must not become admin.
        """
        if not header:
            return ROLE_ANON
        parts = header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return ROLE_ANON
        presented = parts[1].strip()
        if not presented:
            return ROLE_ANON
        if self.admin_token and hmac.compare_digest(presented, self.admin_token):
            return ROLE_ADMIN
        if self.read_token and hmac.compare_digest(presented, self.read_token):
            return ROLE_READ
        return ROLE_ANON


def credential_readiness(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Which credentials are present, by NAME. Values are never read."""
    env = env if env is not None else os.environ
    groups = {}
    for group, names in CREDENTIAL_GROUPS.items():
        present = [n for n in names if env.get(n)]
        missing = [n for n in names if not env.get(n)]
        groups[group] = {
            "required": list(names),
            "present": present,
            "missing": missing,
            "ready": not missing,
        }
    total = sum(len(v) for v in CREDENTIAL_GROUPS.values())
    have = sum(len(g["present"]) for g in groups.values())
    return {"groups": groups, "configured": have, "total": total,
            "ready_groups": [k for k, v in groups.items() if v["ready"]]}


def public_job(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: job.get(k) for k in JOB_PUBLIC_FIELDS}
    # failure_detail is build output and may quote a secret; include a
    # redacted tail rather than the raw field.
    detail = job.get("failure_detail")
    if detail:
        out["failure_detail"] = redact(detail)[-800:]
    return out


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "universal-mobile-cicd-api"
    protocol_version = "HTTP/1.1"

    store: Any
    artifacts: Any
    auth: Auth
    limiter: RateLimiter
    registry_path: pathlib.Path | None = None
    env: dict[str, str] | None = None

    # ------------------------------------------------------------- plumbing

    def log_message(self, fmt, *args):
        LOG.info("%s", redact(fmt % args))

    def _send(self, code: int, payload: dict | list, role: str = ROLE_ANON) -> None:
        body = json.dumps(payload, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _audit(self, role: str, fp: str, code: int) -> None:
        AUDIT.info('{"method":"%s","path":"%s","role":"%s","token":"%s","status":%d}',
                   self.command, redact(self.path), role, fp, code)

    # -------------------------------------------------------------- routing

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        header = self.headers.get("Authorization")
        role = self.auth.role_for(header)
        fp = fingerprint(header.split(None, 1)[-1] if header and " " in header else "")

        # /health is intentionally unauthenticated: an orchestrator probe
        # should not need a credential, and it reveals no job data.
        if path in ("/health", "/healthz") and method == "GET":
            code, payload = self._health()
            self._send(code, payload, role)
            self._audit(ROLE_ANON, "none", code)
            return

        if not self.auth.configured:
            # Fail closed. An API with no tokens configured must not serve
            # data to anyone.
            self._send(503, {"error": "api authentication is not configured"})
            self._audit(role, fp, 503)
            return

        if role == ROLE_ANON:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer realm="api"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            self._audit(role, fp, 401)
            return

        if not self.limiter.allow(fp):
            self._send(429, {"error": "rate limit exceeded",
                             "retry_after_seconds": int(self.limiter.window)}, role)
            self._audit(role, fp, 429)
            return

        routes: list[tuple[str, str, str, Callable[..., tuple[int, Any]]]] = [
            ("GET", ROLE_READ, r"^/api/stats$", self._stats),
            ("GET", ROLE_READ, r"^/api/apps$", self._apps),
            ("GET", ROLE_READ, r"^/api/jobs$", lambda: self._jobs(query)),
            ("GET", ROLE_READ, r"^/api/jobs/([\w-]+)$", self._job),
            ("GET", ROLE_READ, r"^/api/jobs/([\w-]+)/history$", self._history),
            ("GET", ROLE_READ, r"^/api/jobs/([\w-]+)/artifacts$", self._job_artifacts),
            ("GET", ROLE_READ, r"^/api/artifacts$", self._artifacts),
            ("GET", ROLE_READ, r"^/api/credentials$", self._credentials),
            # Mutating routes require admin. Enforced here, so a new handler
            # cannot forget its own check.
            ("POST", ROLE_ADMIN, r"^/api/jobs/([\w-]+)/cancel$", self._cancel),
            ("POST", ROLE_ADMIN, r"^/api/jobs/([\w-]+)/replay$", self._replay),
            ("POST", ROLE_ADMIN, r"^/api/maintenance/recover$", self._recover),
        ]

        for route_method, need, pattern, handler in routes:
            if route_method != method:
                continue
            m = re.match(pattern, path)
            if not m:
                continue
            if need == ROLE_ADMIN and role != ROLE_ADMIN:
                self._send(403, {"error": "admin role required"}, role)
                self._audit(role, fp, 403)
                return
            try:
                code, payload = handler(*m.groups())
            except Exception as exc:
                LOG.exception("handler error")
                # Never return the exception text: it can embed a path or a
                # fragment of build output.
                self._send(500, {"error": f"internal error ({type(exc).__name__})"}, role)
                self._audit(role, fp, 500)
                return
            self._send(code, payload, role)
            self._audit(role, fp, code)
            return

        self._send(404, {"error": "not found"}, role)
        self._audit(role, fp, 404)

    # ------------------------------------------------------------- handlers

    def _health(self) -> tuple[int, dict]:
        problems = []
        if not self.auth.configured:
            problems.append("no API tokens configured")
        try:
            stats = self.store.stats()
        except Exception as exc:
            problems.append(f"job store unreachable ({type(exc).__name__})")
            stats = {}
        return (200 if not problems else 503), {
            "status": "ok" if not problems else "degraded",
            "problems": problems,
            "queue": stats,
            "schema_version": getattr(self.store, "schema_version", None),
        }

    def _stats(self) -> tuple[int, dict]:
        payload = {"queue": self.store.stats()}
        if self.artifacts is not None:
            payload["artifacts"] = self.artifacts.stats()
        payload["credentials"] = {
            k: v["ready"] for k, v in credential_readiness(self.env)["groups"].items()}
        return 200, payload

    def _apps(self) -> tuple[int, dict]:
        """Registered apps, from the committed registry plus live job state."""
        apps: dict[str, Any] = {}
        if self.registry_path and self.registry_path.is_file():
            import yaml
            data = yaml.safe_load(self.registry_path.read_text(encoding="utf-8")) or {}
            for app_id, entry in (data.get("apps") or {}).items():
                entry = entry or {}
                apps[app_id] = {
                    "app_id": app_id,
                    "repository": entry.get("repository"),
                    "android_application_id": entry.get("android_application_id"),
                    "ios_bundle_id": entry.get("ios_bundle_id"),
                    "enabled_platforms": entry.get("enabled_platforms") or [],
                    "enabled_stores": entry.get("enabled_stores") or [],
                    "lifecycle_state": entry.get("lifecycle_state", "DRAFT"),
                    "blockers": entry.get("blockers") or [],
                }
        for app_id, record in apps.items():
            jobs = self.store.list_jobs(app_id=app_id, limit=1)
            record["last_job"] = public_job(jobs[0]) if jobs else None
            succeeded = [j for j in self.store.list_jobs(app_id=app_id, limit=50)
                         if j["state"] == "succeeded"]
            record["last_successful_build"] = public_job(succeeded[0]) if succeeded else None
        return 200, {"apps": sorted(apps.values(), key=lambda a: a["app_id"]),
                     "count": len(apps)}

    def _jobs(self, query: dict[str, list[str]]) -> tuple[int, dict]:
        def one(name, default=None):
            vals = query.get(name)
            return vals[0] if vals else default
        try:
            limit = max(1, min(200, int(one("limit", "50"))))
            offset = max(0, int(one("offset", "0")))
        except ValueError:
            return 400, {"error": "limit and offset must be integers"}
        try:
            jobs = self.store.list_jobs(state=one("state"), app_id=one("app_id"),
                                        limit=limit, offset=offset)
        except Exception as exc:
            if type(exc).__name__ == "JobStoreError":
                return 400, {"error": str(exc)}
            raise
        return 200, {"jobs": [public_job(j) for j in jobs], "count": len(jobs),
                     "limit": limit, "offset": offset}

    def _job(self, job_id: str) -> tuple[int, dict]:
        job = self.store.get(job_id)
        if job is None:
            return 404, {"error": "job not found"}
        return 200, {"job": public_job(job)}

    def _history(self, job_id: str) -> tuple[int, dict]:
        if self.store.get(job_id) is None:
            return 404, {"error": "job not found"}
        events = [{"at": e["at"], "kind": e["kind"], "detail": redact(e["detail"])}
                  for e in self.store.history(job_id)]
        return 200, {"job_id": job_id, "events": events}

    def _job_artifacts(self, job_id: str) -> tuple[int, dict]:
        if self.artifacts is None:
            return 200, {"job_id": job_id, "artifacts": []}
        refs = self.artifacts.list_for_job(job_id)
        return 200, {"job_id": job_id,
                     "artifacts": [r.to_dict() for r in refs], "count": len(refs)}

    def _artifacts(self) -> tuple[int, dict]:
        if self.artifacts is None:
            return 200, {"artifacts": [], "count": 0}
        refs = self.artifacts.list_all()
        return 200, {"artifacts": [r.to_dict() for r in refs], "count": len(refs)}

    def _credentials(self) -> tuple[int, dict]:
        return 200, credential_readiness(self.env)

    def _cancel(self, job_id: str) -> tuple[int, dict]:
        if self.store.get(job_id) is None:
            return 404, {"error": "job not found"}
        ok = self.store.cancel(job_id, "cancelled via management API")
        return (200 if ok else 409), {"job_id": job_id, "cancelled": ok,
                                      **({} if ok else {"error": "job is already terminal"})}

    def _replay(self, job_id: str) -> tuple[int, dict]:
        if self.store.get(job_id) is None:
            return 404, {"error": "job not found"}
        ok = self.store.replay_dead_letter(job_id)
        return (200 if ok else 409), {"job_id": job_id, "replayed": ok,
                                      **({} if ok else {"error": "job is not dead-lettered"})}

    def _recover(self) -> tuple[int, dict]:
        recovered = self.store.recover_expired_leases()
        return 200, {"recovered": recovered, "count": len(recovered)}


def build_api(store, *, artifacts=None, read_token: str = "", admin_token: str = "",
              registry_path: str | os.PathLike | None = None,
              host: str = "127.0.0.1", port: int = 8090,
              rate_limit: int = 120, env: dict[str, str] | None = None
              ) -> ThreadingHTTPServer:
    ApiHandler.store = store
    ApiHandler.artifacts = artifacts
    ApiHandler.auth = Auth(read_token, admin_token)
    ApiHandler.limiter = RateLimiter(limit=rate_limit)
    ApiHandler.registry_path = pathlib.Path(registry_path) if registry_path else None
    ApiHandler.env = env
    return ThreadingHTTPServer((host, port), ApiHandler)


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
    )
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from orchestrator.jobstore import JobStore  # noqa: E402
    from orchestrator.artifacts import ArtifactStore, LocalArtifactBackend  # noqa: E402

    read_token = os.environ.get("API_READ_TOKEN", "")
    admin_token = os.environ.get("API_ADMIN_TOKEN", "")
    if not (read_token or admin_token):
        LOG.error("set API_READ_TOKEN and/or API_ADMIN_TOKEN; refusing to serve")
        return 2

    root = pathlib.Path(os.environ.get("VAR_ROOT", "var"))
    store = JobStore(os.environ.get("JOBSTORE_PATH", root / "jobs.db"))
    artifacts = ArtifactStore(LocalArtifactBackend(root / "artifacts"), root / "artifact-index")
    httpd = build_api(
        store, artifacts=artifacts, read_token=read_token, admin_token=admin_token,
        registry_path=os.environ.get("REGISTRY_PATH", "apps/registry.yml"),
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8090")),
    )
    LOG.info("management API listening on %s", httpd.server_address)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
