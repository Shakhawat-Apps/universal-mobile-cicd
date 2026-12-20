#!/usr/bin/env python3
"""GitHub App webhook receiver - the component that removes per-app YAML.

GitHub Actions cannot run in a repository that contains no workflow file. So
"push to any Flutter repo and the central pipeline builds it" cannot be done
from the app repo at all; something outside it has to observe the push and
start a build centrally. That is this service.

    app repo push -> GitHub App -> THIS -> verify -> dedupe -> dispatch
                                                               |
                                      central repo workflow_dispatch
                                      (checks out the app repo and builds it)

Design constraints this file honours:

* Standard library only. The platform pins PyYAML/jsonschema for validation
  and PyJWT/cryptography for store adapters; a web framework would be a new
  production dependency for ~200 lines of HTTP, so http.server is used.
* Signature verification happens BEFORE the body is parsed or logged. An
  unverified payload is attacker-controlled input and is never interpreted.
* Dedup is keyed on X-GitHub-Delivery. GitHub redelivers on timeout, and a
  redelivery must not produce a second build of the same commit.
* Nothing secret is ever logged. Tokens, the webhook secret and the App
  private key are redacted by `_redact` on every log path.

Run locally:
    WEBHOOK_SECRET=... GITHUB_APP_ID=... GITHUB_APP_PRIVATE_KEY_PATH=... \\
    CENTRAL_REPO=owner/repo python services/webhook/receiver.py

See services/webhook/README.md and .env.example.
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = logging.getLogger("webhook")

# Events that can start work. Anything else is acknowledged and ignored, so
# GitHub does not retry it.
HANDLED_EVENTS = {"push", "installation", "installation_repositories", "ping"}

MAX_BODY_BYTES = 2 * 1024 * 1024  # GitHub caps payloads at ~25MB; we need far less
DEDUP_TTL_SECONDS = 24 * 3600
DEDUP_MAX_ENTRIES = 10_000

_SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{10,}"),
    re.compile(r"ghs_[A-Za-z0-9]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)


def _redact(text: str) -> str:
    """Strip anything token-shaped. Applied to every string that gets logged."""
    out = str(text)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


class Config:
    """Environment-driven configuration. No secret is ever stored on disk by us."""

    def __init__(self, env=None):
        env = env if env is not None else os.environ
        # GH_WEBHOOK_SECRET is the canonical name the credential vault
        # declares and bulk-provisions; WEBHOOK_SECRET is the original
        # local-development name and is kept as an alias. Reading only one
        # of them means a vault-provisioned secret is invisible here and the
        # receiver refuses every delivery for a reason nothing explains.
        self.webhook_secret = (env.get("GH_WEBHOOK_SECRET")
                               or env.get("WEBHOOK_SECRET", ""))
        self.app_id = env.get("GITHUB_APP_ID", "")
        self.private_key_path = env.get("GITHUB_APP_PRIVATE_KEY_PATH", "")
        self.central_repo = env.get("CENTRAL_REPO", "")
        self.dispatch_workflow = env.get("CENTRAL_DISPATCH_WORKFLOW", "build-any-repo.yml")
        self.dispatch_ref = env.get("CENTRAL_DISPATCH_REF", "main")
        self.port = int(env.get("PORT", "8080"))
        self.host = env.get("HOST", "0.0.0.0")
        self.branch_allowlist = [
            b.strip() for b in env.get("BRANCH_ALLOWLIST", "").split(",") if b.strip()
        ]
        self.dry_run = env.get("DRY_RUN", "").lower() in ("1", "true", "yes")
        self.api_base = env.get("GITHUB_API_BASE", "https://api.github.com")

    def missing(self) -> list[str]:
        """Which settings are absent. Reported by /health so a misconfigured
        deployment is visible immediately rather than at the first push."""
        out = []
        if not self.webhook_secret:
            out.append("GH_WEBHOOK_SECRET")
        if not self.central_repo:
            out.append("CENTRAL_REPO")
        if not self.dry_run:
            if not self.app_id:
                out.append("GITHUB_APP_ID")
            if not self.private_key_path:
                out.append("GITHUB_APP_PRIVATE_KEY_PATH")
        return out


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """Constant-time HMAC-SHA256 check of X-Hub-Signature-256.

    Returns False for a missing/garbled header rather than raising, so a
    malformed probe is a clean 401 instead of a 500 that leaks a traceback.
    An empty secret always fails: refusing to verify is never the same as
    verifying successfully.
    """
    if not secret or not header:
        return False
    if not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):])


class DeliveryDedup:
    """Remembers X-GitHub-Delivery ids so a redelivery is a no-op.

    GitHub retries a delivery when our response is slow or non-2xx, and the
    retry carries the SAME delivery id. Without this, a transient timeout
    turns one push into two builds of one commit.

    Bounded by count and age so a long-running process cannot grow forever.
    """

    def __init__(self, ttl=DEDUP_TTL_SECONDS, max_entries=DEDUP_MAX_ENTRIES, clock=time.monotonic):
        self._seen: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._ttl = ttl
        self._max = max_entries
        self._clock = clock
        self._lock = threading.Lock()

    def seen_before(self, delivery_id: str) -> bool:
        if not delivery_id:
            return False
        now = self._clock()
        with self._lock:
            self._evict(now)
            if delivery_id in self._seen:
                return True
            self._seen[delivery_id] = now
            while len(self._seen) > self._max:
                self._seen.popitem(last=False)
            return False

    def _evict(self, now: float) -> None:
        cutoff = now - self._ttl
        while self._seen:
            key, stamp = next(iter(self._seen.items()))
            if stamp < cutoff:
                self._seen.popitem(last=False)
            else:
                break

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


def idempotency_key(repo_full_name: str, sha: str, platform: str = "all") -> str:
    """Stable key for one unit of build work.

    Keyed on repo + commit + platform, NOT on the delivery id: two different
    deliveries describing the same commit are the same build, and the central
    side uses this to refuse a duplicate release.
    """
    raw = f"{repo_full_name}@{sha}:{platform}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def parse_push(payload: dict) -> dict | None:
    """Extract what a build needs from a push event.

    Returns None for events that must not build: branch/tag deletions, and
    zero-commit pushes (which GitHub sends for things like branch creation
    from an existing sha).
    """
    if payload.get("deleted"):
        return None
    repo = payload.get("repository") or {}
    full_name = repo.get("full_name")
    sha = payload.get("after") or ""
    ref = payload.get("ref") or ""
    if not full_name or not sha or not ref:
        return None
    if set(sha) == {"0"}:  # all-zero sha means the ref was deleted
        return None
    commits = payload.get("commits")
    if isinstance(commits, list) and not commits and not payload.get("forced"):
        return None
    branch = ref.split("refs/heads/", 1)[1] if ref.startswith("refs/heads/") else None
    tag = ref.split("refs/tags/", 1)[1] if ref.startswith("refs/tags/") else None
    return {
        "repository": full_name,
        "repository_id": repo.get("id"),
        "default_branch": repo.get("default_branch"),
        "private": bool(repo.get("private")),
        "sha": sha,
        "ref": ref,
        "branch": branch,
        "tag": tag,
        "installation_id": (payload.get("installation") or {}).get("id"),
        "idempotency_key": idempotency_key(full_name, sha),
    }


def should_build(job: dict, allowlist: list[str]) -> bool:
    """Tag pushes always build. Branch pushes build when the branch is the
    default branch or is explicitly allowlisted -- so a push to a scratch
    branch on one of 100+ apps does not consume a runner."""
    if job.get("tag"):
        return True
    branch = job.get("branch")
    if not branch:
        return False
    if allowlist:
        return branch in allowlist
    return branch == (job.get("default_branch") or "main")


class GitHubAppAuth:
    """App JWT -> installation token. Uses PyJWT + cryptography, both already
    pinned by the platform for the store adapters."""

    def __init__(self, app_id: str, private_key_path: str, api_base: str):
        self.app_id = app_id
        self.private_key_path = private_key_path
        self.api_base = api_base.rstrip("/")

    def _app_jwt(self) -> str:
        import jwt  # pinned: PyJWT
        with open(self.private_key_path, "rb") as fh:
            key = fh.read()
        now = int(time.time())
        # iat backdated 60s: GitHub rejects a JWT whose iat is in the future,
        # and small clock skew between a container and GitHub is normal.
        payload = {"iat": now - 60, "exp": now + 540, "iss": self.app_id}
        return jwt.encode(payload, key, algorithm="RS256")

    def installation_token(self, installation_id: int) -> str:
        req = urllib.request.Request(
            f"{self.api_base}/app/installations/{installation_id}/access_tokens",
            method="POST",
            headers={
                "Authorization": f"Bearer {self._app_jwt()}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "universal-mobile-cicd-webhook",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())["token"]


class Dispatcher:
    """Starts the central build by firing workflow_dispatch on the CENTRAL
    repo, passing the app repo and sha as inputs. The app repo therefore needs
    no workflow file of its own."""

    def __init__(self, config: Config, auth: GitHubAppAuth | None = None, opener=None):
        self.config = config
        self.auth = auth
        self._opener = opener or urllib.request.urlopen

    def dispatch(self, job: dict) -> dict:
        inputs = {
            "repository": job["repository"],
            "ref": job["sha"],
            "idempotency_key": job["idempotency_key"],
        }
        if job.get("tag"):
            inputs["tag"] = job["tag"]

        if self.config.dry_run:
            LOG.info("DRY_RUN: would dispatch %s", _redact(json.dumps(inputs)))
            return {"status": "dry_run", "inputs": inputs}

        token = self.auth.installation_token(job["installation_id"]) if self.auth else None
        url = (f"{self.config.api_base}/repos/{self.config.central_repo}"
               f"/actions/workflows/{self.config.dispatch_workflow}/dispatches")
        body = json.dumps({"ref": self.config.dispatch_ref, "inputs": inputs}).encode()
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "universal-mobile-cicd-webhook",
            },
        )
        try:
            with self._opener(req, timeout=30) as resp:
                return {"status": "dispatched", "http_status": resp.status,
                        "idempotency_key": job["idempotency_key"]}
        except urllib.error.HTTPError as exc:
            # Never echo the response body unredacted; it can quote headers.
            LOG.error("dispatch failed: HTTP %s %s", exc.code, _redact(exc.reason or ""))
            return {"status": "error", "http_status": exc.code}


class Handler(BaseHTTPRequestHandler):
    server_version = "universal-mobile-cicd-webhook"
    config: Config
    dedup: DeliveryDedup
    dispatcher: Dispatcher

    def log_message(self, fmt, *args):  # route through logging, redacted
        LOG.info("%s", _redact(fmt % args))

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("/health", "/healthz"):
            missing = self.config.missing()
            self._json(200 if not missing else 503, {
                "status": "ok" if not missing else "misconfigured",
                "missing_configuration": missing,
                "dedup_entries": len(self.dedup),
                "dry_run": self.config.dry_run,
            })
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") not in ("", "/webhook", "/github/webhook"):
            self._json(404, {"error": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._json(400, {"error": "bad content-length"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._json(413, {"error": "payload size rejected"})
            return

        body = self.rfile.read(length)

        # Verify BEFORE parsing. An unverified body is hostile input.
        if not verify_signature(self.config.webhook_secret, body,
                                self.headers.get("X-Hub-Signature-256")):
            LOG.warning("rejected delivery with invalid signature")
            self._json(401, {"error": "invalid signature"})
            return

        event = self.headers.get("X-GitHub-Event", "")
        delivery = self.headers.get("X-GitHub-Delivery", "")

        if event not in HANDLED_EVENTS:
            self._json(202, {"status": "ignored", "event": event})
            return
        if event == "ping":
            self._json(200, {"status": "pong"})
            return

        # Dedup after signature so an unauthenticated id cannot poison the cache.
        if self.dedup.seen_before(delivery):
            self._json(200, {"status": "duplicate_ignored", "delivery": delivery})
            return

        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid json"})
            return

        if event in ("installation", "installation_repositories"):
            repos = [r.get("full_name") for r in (payload.get("repositories")
                                                  or payload.get("repositories_added") or [])]
            LOG.info("installation %s for %d repo(s)", payload.get("action"), len(repos))
            self._json(202, {"status": "installation_recorded",
                             "action": payload.get("action"), "repositories": repos})
            return

        job = parse_push(payload)
        if job is None:
            self._json(202, {"status": "no_build_required"})
            return
        if not should_build(job, self.config.branch_allowlist):
            self._json(202, {"status": "branch_not_built", "branch": job.get("branch")})
            return

        result = self.dispatcher.dispatch(job)
        self._json(202 if result.get("status") != "error" else 502,
                   {"status": result.get("status"), "repository": job["repository"],
                    "sha": job["sha"], "idempotency_key": job["idempotency_key"]})


def build_server(config: Config | None = None) -> ThreadingHTTPServer:
    config = config or Config()
    auth = None
    if not config.dry_run and config.app_id and config.private_key_path:
        auth = GitHubAppAuth(config.app_id, config.private_key_path, config.api_base)
    Handler.config = config
    Handler.dedup = DeliveryDedup()
    Handler.dispatcher = Dispatcher(config, auth)
    return ThreadingHTTPServer((config.host, config.port), Handler)


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format='{"ts":"%(asctime)s","level":"%(levelname)s","msg":"%(message)s"}',
    )
    config = Config()
    missing = config.missing()
    if missing:
        LOG.error("missing required configuration: %s", ", ".join(missing))
        return 2

    httpd = build_server(config)

    def shutdown(signum, _frame):
        LOG.info("signal %s received, shutting down", signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, shutdown)
        except (ValueError, AttributeError):
            pass  # not available on every platform / non-main thread

    LOG.info("listening on %s:%s dispatch=%s/%s", config.host, config.port,
             config.central_repo, config.dispatch_workflow)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        LOG.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
