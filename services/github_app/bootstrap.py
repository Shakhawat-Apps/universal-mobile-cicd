#!/usr/bin/env python3
"""Phase B - GitHub App bootstrap, installation and repository discovery.

The App is how the platform reaches many repositories without a long-lived
personal token. Three things it provides that a PAT does not: installation
tokens that expire in an hour, per-repository scoping chosen by the installer
rather than the token holder, and an audit trail attributing actions to the App.

Token lifetime is the whole design constraint
---------------------------------------------
* The App JWT is signed with the App's private key and GitHub rejects it if
  ``exp - iat`` exceeds 10 minutes, or if ``iat`` is in the future by even a
  second. Container clocks drift, so ``iat`` is backdated 60s and ``exp`` is
  set to 9 minutes - inside the limit with room for skew in both directions.
* An installation token lasts one hour. It is cached and renewed early
  (``RENEW_MARGIN_SECONDS`` before expiry) because a token that expires
  mid-clone fails the clone, not the next request.

Permissions
-----------
``MINIMUM_PERMISSIONS`` is deliberately small: ``contents: read`` is all a
clone needs, and ``actions: write`` exists only to dispatch the central
workflow. No administration, no write access to app repositories. A missing
permission is reported by name rather than inferred from a 404, because
GitHub answers an unauthorised private read with 404 and that is
indistinguishable from a repository that does not exist.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterable, Sequence

LOG = logging.getLogger("github_app.bootstrap")
AUDIT = logging.getLogger("github_app.audit")

API_BASE = "https://api.github.com"

JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 540          # 9 min; GitHub's hard ceiling is 600
MAX_JWT_LIFETIME_SECONDS = 600
RENEW_MARGIN_SECONDS = 300          # renew an installation token 5 min early
DEFAULT_PAGE_SIZE = 100

# Least privilege. Each entry needs a demonstrated technical reason.
MINIMUM_PERMISSIONS: dict[str, str] = {
    "contents": "read",     # actions/checkout clone of the app repo
    "metadata": "read",     # implicitly granted; listed for completeness
    "actions": "write",     # workflow_dispatch of the central build workflow
}

SUBSCRIBED_EVENTS = ("push", "installation", "installation_repositories")

_SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{10,}"),
    re.compile(r"ghs_[A-Za-z0-9]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)


def redact(text: Any) -> str:
    out = str(text or "")
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


class GitHubAppError(Exception):
    pass


class PermanentAuthError(GitHubAppError):
    """401/403 that will not improve on retry. Never retried."""


class RateLimited(GitHubAppError):
    def __init__(self, message: str, reset_at: float | None = None):
        super().__init__(message)
        self.reset_at = reset_at


# ------------------------------------------------------------- manifest

def app_manifest(*, name: str, base_url: str, webhook_url: str,
                 setup_url: str | None = None) -> dict[str, Any]:
    """The manifest GitHub consumes at /settings/apps/new?manifest=...

    Generated rather than hand-written so the declared permissions cannot
    drift from MINIMUM_PERMISSIONS, which is what the client actually verifies
    against at runtime.
    """
    manifest = {
        "name": name,
        "url": base_url,
        "hook_attributes": {"url": webhook_url, "active": True},
        "redirect_url": f"{base_url.rstrip('/')}/github-app/created",
        "public": False,
        "default_permissions": dict(MINIMUM_PERMISSIONS),
        "default_events": list(SUBSCRIBED_EVENTS),
    }
    if setup_url:
        manifest["setup_url"] = setup_url
    return manifest


def bootstrap_instructions(manifest: dict[str, Any], *,
                           org: str | None = None) -> str:
    """Steps a human must perform. App IDs and private keys cannot be
    generated programmatically, so this is guidance, not automation."""
    where = f"https://github.com/organizations/{org}/settings/apps/new" if org \
        else "https://github.com/settings/apps/new"
    perms = "\n".join(f"      - {k}: {v}" for k, v in manifest["default_permissions"].items())
    events = "\n".join(f"      - {e}" for e in manifest["default_events"])
    return f"""GitHub App registration (manual - App IDs and private keys cannot be minted by API)

 1. Open: {where}
 2. Name:        {manifest['name']}
 3. Homepage:    {manifest['url']}
 4. Webhook URL: {manifest['hook_attributes']['url']}
 5. Webhook secret: generate 32+ random bytes; store as GH_WEBHOOK_SECRET.
 6. Repository permissions (grant ONLY these):
{perms}
 7. Subscribe to events:
{events}
 8. Create the App, then "Generate a private key" and download the .pem.
 9. Store:
      GH_APP_ID          = the numeric App ID shown on the App's page
      GH_APP_PRIVATE_KEY = the full contents of the downloaded .pem
      GH_WEBHOOK_SECRET  = the secret from step 5
10. Install the App on the repositories to build ("Install App" tab).

Do not grant administration or any write permission beyond actions: write.
Nothing in this platform requires them."""


# ---------------------------------------------------------- credentials

@dataclasses.dataclass
class AppCredentials:
    app_id: str
    private_key_pem: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "AppCredentials":
        env = env if env is not None else os.environ
        app_id = env.get("GH_APP_ID", "").strip()
        key = env.get("GH_APP_PRIVATE_KEY", "")
        if not key and env.get("GH_APP_PRIVATE_KEY_PATH"):
            path = pathlib.Path(env["GH_APP_PRIVATE_KEY_PATH"])
            if path.is_file():
                key = path.read_text(encoding="utf-8")
        missing = [n for n, v in (("GH_APP_ID", app_id), ("GH_APP_PRIVATE_KEY", key)) if not v]
        if missing:
            raise GitHubAppError(f"missing App credentials: {', '.join(missing)}")
        return cls(app_id=app_id, private_key_pem=key)

    def validate(self) -> list[str]:
        problems = []
        if not self.app_id.isdigit():
            problems.append("GH_APP_ID is not numeric")
        if "-----BEGIN" not in self.private_key_pem:
            problems.append("GH_APP_PRIVATE_KEY is not PEM-shaped")
        elif "PRIVATE KEY" not in self.private_key_pem:
            problems.append("GH_APP_PRIVATE_KEY is a PEM but not a private key")
        return problems


class AppAuth:
    """Mints the App JWT. Real RS256; no stub path exists."""

    def __init__(self, credentials: AppCredentials, *, clock: Callable[[], float] = time.time):
        self.credentials = credentials
        self._clock = clock

    def jwt(self, *, lifetime: int = JWT_LIFETIME_SECONDS) -> str:
        if lifetime > MAX_JWT_LIFETIME_SECONDS:
            raise GitHubAppError(
                f"JWT lifetime {lifetime}s exceeds GitHub's {MAX_JWT_LIFETIME_SECONDS}s maximum")
        try:
            import jwt as pyjwt
        except ImportError as exc:
            raise GitHubAppError(
                "PyJWT is required to sign the App JWT; install requirements/vault.txt"
            ) from exc
        now = int(self._clock())
        payload = {
            # Backdated: GitHub rejects a future iat, and container clocks drift.
            "iat": now - JWT_BACKDATE_SECONDS,
            "exp": now + lifetime,
            "iss": self.credentials.app_id,
        }
        return pyjwt.encode(payload, self.credentials.private_key_pem, algorithm="RS256")


@dataclasses.dataclass
class InstallationToken:
    token: str
    expires_at: float
    permissions: dict[str, str] = dataclasses.field(default_factory=dict)
    repository_selection: str = "all"

    def expiring_within(self, seconds: float, *, now: float | None = None) -> bool:
        return (self.expires_at - (now if now is not None else time.time())) <= seconds

    def __repr__(self) -> str:  # never print the token
        return (f"InstallationToken(expires_at={self.expires_at}, "
                f"selection={self.repository_selection!r}, token=[REDACTED])")


# -------------------------------------------------------------- client

class GitHubAppClient:
    def __init__(self, auth: AppAuth, *, api_base: str = API_BASE,
                 opener: Callable[..., Any] | None = None,
                 clock: Callable[[], float] = time.time,
                 sleeper: Callable[[float], None] = time.sleep,
                 max_attempts: int = 3):
        self.auth = auth
        self.api_base = api_base.rstrip("/")
        self._opener = opener or urllib.request.urlopen
        self._clock = clock
        self._sleep = sleeper
        self.max_attempts = max(1, max_attempts)
        self._tokens: dict[int, InstallationToken] = {}

    # ---- transport

    def _request(self, path: str, *, method: str = "GET", token: str | None = None,
                 body: dict | None = None) -> tuple[int, Any, dict[str, str]]:
        url = path if path.startswith("http") else f"{self.api_base}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "universal-mobile-cicd",
            "Authorization": f"Bearer {token or self.auth.jwt()}",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers)
        try:
            with self._opener(req, timeout=30) as resp:
                raw = resp.read()
                hdrs = {k.lower(): v for k, v in dict(resp.headers).items()}
                return resp.status, (json.loads(raw) if raw else {}), hdrs
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in dict(exc.headers or {}).items()}
            if exc.code in (401, 403):
                remaining = hdrs.get("x-ratelimit-remaining")
                if remaining == "0":
                    reset = hdrs.get("x-ratelimit-reset")
                    raise RateLimited("GitHub rate limit exhausted",
                                      float(reset) if reset else None) from exc
                # A 403 that is not rate limiting is a permissions problem and
                # will read identically on every retry.
                raise PermanentAuthError(
                    f"HTTP {exc.code} from {path}: check App permissions and installation"
                ) from exc
            if exc.code == 404:
                return 404, {}, hdrs
            raise GitHubAppError(f"HTTP {exc.code} from {path}") from exc

    def _request_with_retry(self, path: str, **kw) -> tuple[int, Any, dict[str, str]]:
        last: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return self._request(path, **kw)
            except PermanentAuthError:
                raise                       # never retried
            except RateLimited as exc:
                last = exc
                if attempt >= self.max_attempts:
                    break
                wait = 1.0
                if exc.reset_at:
                    wait = max(1.0, min(exc.reset_at - self._clock(), 900))
                LOG.warning("rate limited; waiting %.0fs", wait)
                self._sleep(wait)
            except GitHubAppError as exc:
                last = exc
                if attempt >= self.max_attempts:
                    break
                self._sleep(0.5 * (2 ** (attempt - 1)))
        raise GitHubAppError(f"request to {path} failed after {self.max_attempts} attempt(s)") from last

    def _paginate(self, path: str, key: str | None = None, *,
                  token: str | None = None) -> list[dict[str, Any]]:
        """Follow RFC-5988 Link rel="next" rather than incrementing ?page=.

        Incrementing a page counter silently stops at whatever the caller
        guessed the page size was; with 100+ repositories that quietly loses
        installations.
        """
        items: list[dict[str, Any]] = []
        sep = "&" if "?" in path else "?"
        url = f"{path}{sep}per_page={DEFAULT_PAGE_SIZE}"
        seen = 0
        while url:
            status, data, headers = self._request_with_retry(url, token=token)
            if status == 404:
                break
            page = data.get(key, []) if (key and isinstance(data, dict)) else data
            if isinstance(page, list):
                items.extend(page)
            link = headers.get("link", "")
            m = re.search(r'<([^>]+)>;\s*rel="next"', link)
            url = m.group(1) if m else None
            seen += 1
            if seen > 100:               # hard stop: never loop forever on a bad Link
                LOG.warning("pagination exceeded 100 pages for %s; stopping", path)
                break
        return items

    # ---- installations

    def list_installations(self) -> list[dict[str, Any]]:
        return self._paginate("/app/installations")

    def installation_for(self, owner: str, repo: str | None = None) -> dict[str, Any] | None:
        path = f"/repos/{owner}/{repo}/installation" if repo else f"/orgs/{owner}/installation"
        status, data, _ = self._request_with_retry(path)
        return None if status == 404 else data

    def installation_token(self, installation_id: int, *,
                           repositories: Sequence[str] | None = None,
                           force: bool = False) -> InstallationToken:
        cached = self._tokens.get(installation_id)
        if (cached and not force and not repositories
                and not cached.expiring_within(RENEW_MARGIN_SECONDS, now=self._clock())):
            return cached

        body: dict[str, Any] = {}
        if repositories:
            body["repositories"] = list(repositories)
        _status, data, _ = self._request_with_retry(
            f"/app/installations/{installation_id}/access_tokens",
            method="POST", body=body or None)
        expires = data.get("expires_at")
        expires_at = self._clock() + 3600
        if isinstance(expires, str):
            try:
                import datetime as dtm
                expires_at = dtm.datetime.fromisoformat(
                    expires.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        token = InstallationToken(
            token=data.get("token", ""), expires_at=expires_at,
            permissions=data.get("permissions") or {},
            repository_selection=data.get("repository_selection", "all"))
        if not token.token:
            raise GitHubAppError("installation token response contained no token")
        if not repositories:
            self._tokens[installation_id] = token
        AUDIT.info('{"action":"installation_token","installation":%d,"selection":"%s"}',
                   installation_id, token.repository_selection)
        return token

    def verify_permissions(self, token: InstallationToken,
                           required: dict[str, str] | None = None) -> dict[str, Any]:
        """Compare granted permissions against what the platform needs.

        Reported by NAME. Inferring a missing permission from a 404 is
        impossible: GitHub returns 404 for an unauthorised private read, which
        looks exactly like a repository that does not exist.
        """
        required = required or MINIMUM_PERMISSIONS
        rank = {"read": 1, "write": 2, "admin": 3}
        granted = token.permissions or {}
        missing, insufficient = [], []
        for name, level in required.items():
            if name == "metadata":
                continue             # implicitly granted alongside any permission
            have = granted.get(name)
            if have is None:
                missing.append(name)
            elif rank.get(have, 0) < rank.get(level, 0):
                insufficient.append({"permission": name, "granted": have, "required": level})
        return {"ok": not missing and not insufficient, "missing": missing,
                "insufficient": insufficient, "granted": dict(granted)}

    # ---- repositories

    def list_installation_repositories(self, installation_id: int) -> list[dict[str, Any]]:
        token = self.installation_token(installation_id)
        return self._paginate("/installation/repositories", key="repositories",
                              token=token.token)

    def discover_repositories(self) -> list[dict[str, Any]]:
        """Every repository reachable through every installation.

        Deduplicated on repository id: a repository can be reachable through
        more than one installation (user and org), and onboarding it twice
        would create two registry entries for one codebase.
        """
        out: dict[int, dict[str, Any]] = {}
        for inst in self.list_installations():
            iid = inst.get("id")
            if not iid:
                continue
            try:
                repos = self.list_installation_repositories(iid)
            except PermanentAuthError as exc:
                LOG.warning("installation %s not accessible: %s", iid, redact(exc))
                continue
            for repo in repos:
                rid = repo.get("id")
                if rid is None or rid in out:
                    continue
                out[rid] = {
                    "repository_id": rid,
                    "full_name": repo.get("full_name"),
                    "private": bool(repo.get("private")),
                    "default_branch": repo.get("default_branch"),
                    "language": repo.get("language"),
                    "archived": bool(repo.get("archived")),
                    "installation_id": iid,
                }
        return sorted(out.values(), key=lambda r: r["full_name"] or "")


# ------------------------------------------------------------ onboarding

def eligible_for_onboarding(repo: dict[str, Any]) -> tuple[bool, str]:
    if repo.get("archived"):
        return False, "archived"
    if not repo.get("full_name"):
        return False, "no full_name"
    if not repo.get("default_branch"):
        return False, "no default branch (empty repository)"
    return True, "eligible"


def plan_onboarding(discovered: Iterable[dict[str, Any]],
                    already_registered: Iterable[str]) -> dict[str, Any]:
    """Decide what to onboard. Idempotent: an already-registered repository is
    reported as such rather than queued again."""
    registered = {r.lower() for r in already_registered}
    to_onboard, skipped, existing = [], [], []
    for repo in discovered:
        name = (repo.get("full_name") or "")
        if name.lower() in registered:
            existing.append(name)
            continue
        ok, reason = eligible_for_onboarding(repo)
        (to_onboard if ok else skipped).append(
            name if ok else {"repository": name, "reason": reason})
    return {"to_onboard": to_onboard, "already_registered": existing,
            "skipped": skipped,
            "counts": {"to_onboard": len(to_onboard), "already_registered": len(existing),
                       "skipped": len(skipped)}}


def readiness(env: dict[str, str] | None = None) -> dict[str, Any]:
    env = env if env is not None else os.environ
    names = ("GH_APP_ID", "GH_APP_PRIVATE_KEY", "GH_WEBHOOK_SECRET")
    present = [n for n in names if env.get(n)]
    if "GH_APP_PRIVATE_KEY" not in present and env.get("GH_APP_PRIVATE_KEY_PATH"):
        if pathlib.Path(env["GH_APP_PRIVATE_KEY_PATH"]).is_file():
            present.append("GH_APP_PRIVATE_KEY")
    missing = [n for n in names if n not in present]
    return {"present": sorted(present), "missing": missing, "ready": not missing}
