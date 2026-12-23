#!/usr/bin/env python3
"""Phase 2 - credential vault and bulk GitHub repository secret provisioning.

Pushes shared platform credentials into many authorised repositories at once,
so onboarding app number 97 does not mean 12 manual paste operations.

Why sealed boxes need PyNaCl
---------------------------
GitHub's Actions secrets API requires the value encrypted with a libsodium
*sealed box* (X25519 + XSalsa20-Poly1305) against the repository's public key.
The platform's pinned ``cryptography`` provides X25519 but not Salsa20
(``hasattr(algorithms, "Salsa20") is False``), so a sealed box cannot be built
from it. Two real backends are therefore provided:

* ``PyNaClSealedBox``  - genuine libsodium via PyNaCl. Pinned in
  ``requirements/vault.txt``, which is optional precisely because the second
  backend needs nothing.
* ``GhCliSealedBox``   - delegates to ``gh secret set``, which performs the
  same encryption itself. Needs no Python dependency at all.

Both are real. Neither fabricates an encryption step.

Safety rule that is enforced in code, not documentation
------------------------------------------------------
App-specific signing material - an Android keystore, an Apple distribution
certificate, a provisioning profile - must never be fanned out across
repositories. Doing so would let any app sign as any other. ``bulk_provision``
refuses app-scoped credentials outright; they are reachable only through
``provision_one`` with an explicit repository. See ``CredentialSpec.scope``.

Reading secrets back is impossible by design: GitHub never returns a secret
value. Nothing here attempts it; only names and metadata are read.
"""
from __future__ import annotations

import base64
import dataclasses
import json
import logging
import os
import pathlib
import re
import subprocess
import time
from typing import Any, Callable, Iterable, Sequence

LOG = logging.getLogger("vault.provisioner")
AUDIT = logging.getLogger("vault.audit")

SCOPE_SHARED = "shared"      # safe to fan out to every authorised repo
SCOPE_APP = "app"            # one app only; fanning out is a security defect

KIND_TEXT = "text"
KIND_JSON = "json"
KIND_BASE64_FILE = "base64-file"   # raw file, base64-encoded at provision time
KIND_PEM = "pem"


@dataclasses.dataclass(frozen=True)
class CredentialSpec:
    name: str
    scope: str
    kind: str
    description: str
    required_json_keys: tuple[str, ...] = ()


# Shared credential names exactly as briefed. Grouped so a provisioning run
# can target one provider without touching the rest.
SHARED_CREDENTIALS: tuple[CredentialSpec, ...] = (
    CredentialSpec("GH_APP_ID", SCOPE_SHARED, KIND_TEXT, "GitHub App numeric id"),
    CredentialSpec("GH_APP_PRIVATE_KEY", SCOPE_SHARED, KIND_PEM, "GitHub App private key (PEM)"),
    CredentialSpec("GH_WEBHOOK_SECRET", SCOPE_SHARED, KIND_TEXT, "Webhook HMAC secret"),
    CredentialSpec("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", SCOPE_SHARED, KIND_JSON,
                   "Play Developer API service account",
                   ("type", "project_id", "private_key", "client_email")),
    CredentialSpec("APP_STORE_CONNECT_API_KEY", SCOPE_SHARED, KIND_PEM,
                   "App Store Connect .p8 key"),
    CredentialSpec("APP_STORE_CONNECT_ISSUER_ID", SCOPE_SHARED, KIND_TEXT, "ASC issuer id"),
    CredentialSpec("APP_STORE_CONNECT_KEY_ID", SCOPE_SHARED, KIND_TEXT, "ASC key id"),
    CredentialSpec("APPLE_TEAM_ID", SCOPE_SHARED, KIND_TEXT, "Apple Team ID"),
    # The Huawei adapter (scripts/store_huawei_deploy.py) authenticates with the
    # legacy API-client pair and reads HUAWEI_CLIENT_ID / HUAWEI_CLIENT_SECRET.
    # HUAWEI_SERVICE_ACCOUNT_JSON is Huawei's newer Service Account mode, which
    # this platform does NOT yet implement - see CONSUMED_BY below and
    # docs/huawei.md. It is declared so the vault can carry it, and flagged as
    # unconsumed so nobody concludes that configuring it enables Huawei.
    CredentialSpec("HUAWEI_CLIENT_ID", SCOPE_SHARED, KIND_TEXT, "AppGallery API client id"),
    CredentialSpec("HUAWEI_CLIENT_SECRET", SCOPE_SHARED, KIND_TEXT,
                   "AppGallery API client secret - what the adapter actually reads"),
    CredentialSpec("HUAWEI_SERVICE_ACCOUNT_JSON", SCOPE_SHARED, KIND_JSON,
                   "AppGallery Service Account (NOT yet consumed by any adapter)"),
    CredentialSpec("APP_REPO_TOKEN", SCOPE_SHARED, KIND_TEXT,
                   "Contents: Read-only token used to clone app repos centrally"),
    CredentialSpec("GCP_PROJECT_ID", SCOPE_SHARED, KIND_TEXT, "Google Cloud project id"),
    CredentialSpec("GCP_SERVICE_ACCOUNT_JSON", SCOPE_SHARED, KIND_JSON,
                   "Google Cloud deploy service account",
                   ("type", "project_id", "private_key", "client_email")),
    CredentialSpec("SAMSUNG_SERVICE_ACCOUNT_ID", SCOPE_SHARED, KIND_TEXT, "Seller API account id"),
    CredentialSpec("SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY", SCOPE_SHARED, KIND_PEM,
                   "Seller API private key (PEM)"),
)

# App-scoped material. Present so it can be validated and provisioned to ONE
# repository, and so bulk_provision has something concrete to refuse.
APP_CREDENTIALS: tuple[CredentialSpec, ...] = (
    CredentialSpec("ANDROID_KEYSTORE_BASE64", SCOPE_APP, KIND_BASE64_FILE,
                   "Upload keystore for exactly one app"),
    CredentialSpec("ANDROID_KEYSTORE_PASSWORD", SCOPE_APP, KIND_TEXT, "Keystore password"),
    CredentialSpec("ANDROID_KEY_ALIAS", SCOPE_APP, KIND_TEXT, "Key alias"),
    CredentialSpec("ANDROID_KEY_PASSWORD", SCOPE_APP, KIND_TEXT, "Key password"),
    CredentialSpec("IOS_DISTRIBUTION_CERTIFICATE_BASE64", SCOPE_APP, KIND_BASE64_FILE,
                   "Apple distribution certificate (.p12)"),
    CredentialSpec("IOS_DISTRIBUTION_CERTIFICATE_PASSWORD", SCOPE_APP, KIND_TEXT,
                   "Certificate password"),
    CredentialSpec("IOS_PROVISIONING_PROFILE_BASE64", SCOPE_APP, KIND_BASE64_FILE,
                   "Provisioning profile for one bundle id"),
    # Read by .github/workflows/build-ios-ipa.yml. reusable-ios.yml reads the
    # older IOS_DISTRIBUTION_* pair above; both consumers are real, so both
    # name sets are canonical for their workflow.
    CredentialSpec("APPLE_DISTRIBUTION_CERTIFICATE_P12_BASE64", SCOPE_APP, KIND_BASE64_FILE,
                   "Apple distribution certificate (.p12), read by build-ios-ipa.yml"),
    CredentialSpec("APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD", SCOPE_APP, KIND_TEXT,
                   ".p12 password, read by build-ios-ipa.yml (alias IOS_P12_PASSWORD)"),
    CredentialSpec("SAMSUNG_CONTENT_ID", SCOPE_APP, KIND_TEXT,
                   "Galaxy Store content id for one app (an identifier, not a secret)"),
    CredentialSpec("FIREBASE_SERVICE_ACCOUNT_JSON", SCOPE_APP, KIND_JSON,
                   "Firebase deploy service account",
                   ("type", "project_id", "private_key", "client_email")),
)

# Credentials no adapter or workflow reads yet. Configuring one of these does
# NOT enable its provider. Kept explicit so the readiness report can say so
# rather than letting "present" imply "working".
UNCONSUMED_CREDENTIALS: frozenset[str] = frozenset({
    "HUAWEI_SERVICE_ACCOUNT_JSON",   # platform implements API-client mode only
    "IOS_TEAM_ID",                   # declared in reusable-ios.yml, never read
    "GCP_PROJECT_ID",                # no Terraform/gcloud consumer exists yet
    "GCP_SERVICE_ACCOUNT_JSON",      # no Terraform/gcloud consumer exists yet
})


# Alternate names that consumers ALSO accept. A configured alias is valid,
# so the auditor must recognise it instead of calling it a typo of a
# different credential - that advice would make an operator rename a
# working secret.
CREDENTIAL_ALIASES: dict[str, str] = {
    "IOS_P12_PASSWORD": "APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD",
    "WEBHOOK_SECRET": "GH_WEBHOOK_SECRET",
    "APP_STORE_CONNECT_API_KEY_P8": "APP_STORE_CONNECT_API_KEY",
}


ALL_CREDENTIALS: dict[str, CredentialSpec] = {
    spec.name: spec for spec in (*SHARED_CREDENTIALS, *APP_CREDENTIALS)
}

_SECRET_SHAPES = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{10,}"),
)


class ProvisionError(Exception):
    pass


class SecurityViolation(ProvisionError):
    """An operation that would weaken isolation between apps."""


def assert_no_secret_in(text: str, label: str) -> None:
    """Guard against a caller logging or committing a value by accident."""
    for pat in _SECRET_SHAPES:
        if pat.search(text or ""):
            raise SecurityViolation(f"{label} appears to contain secret material")


# ----------------------------------------------------------------- vaults

class EnvVault:
    """Credential values from the process environment."""

    def __init__(self, env: dict[str, str] | None = None):
        self._env = env if env is not None else os.environ

    def get(self, name: str) -> str | None:
        return self._env.get(name) or None

    def available(self) -> list[str]:
        return [n for n in ALL_CREDENTIALS if self._env.get(n)]


class FileVault:
    """Credential values from a directory of files, one per credential name.

    Mirrors the existing credentials/ staging convention so material already
    prepared for bootstrap.ps1 is reusable without being retyped.
    """

    def __init__(self, root: str | os.PathLike):
        self.root = pathlib.Path(root)

    def _path(self, name: str) -> pathlib.Path:
        safe = re.sub(r"[^A-Z0-9_]", "", name.upper())
        if safe != name:
            raise ProvisionError(f"unsafe credential name {name!r}")
        return self.root / safe

    def get(self, name: str) -> str | None:
        path = self._path(name)
        if not path.is_file():
            return None
        spec = ALL_CREDENTIALS.get(name)
        data = path.read_bytes()
        if spec is not None and spec.kind == KIND_BASE64_FILE:
            # Encode here rather than expecting a pre-encoded file: a
            # pre-encoded one would be double-encoded and fail at use time.
            return base64.b64encode(data).decode()
        return data.decode("utf-8", "replace")

    def available(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(n for n in ALL_CREDENTIALS if self._path(n).is_file())


class GoogleSecretManagerVault:
    """Secret Manager backed vault.

    Requires an injected client exposing access_secret_version(name=...), the
    google-cloud-secret-manager shape. That library is not a platform
    dependency, so the client is supplied by the caller. Raises rather than
    silently returning None, because a vault that reports "credential absent"
    when it actually cannot reach the backend would make a provisioning run
    look merely incomplete instead of broken.
    """

    def __init__(self, project_id: str, client: Any = None, version: str = "latest"):
        if not project_id:
            raise ProvisionError("project_id is required")
        if client is None:
            raise ProvisionError(
                "GoogleSecretManagerVault requires a Secret Manager client; "
                "google-cloud-secret-manager is not a platform dependency, so pass "
                "one in. Use EnvVault or FileVault for local runs.")
        self.project_id = project_id
        self.client = client
        self.version = version

    def get(self, name: str) -> str | None:
        path = f"projects/{self.project_id}/secrets/{name}/versions/{self.version}"
        try:
            response = self.client.access_secret_version(name=path)
        except Exception as exc:
            if "not found" in str(exc).lower() or "NotFound" in type(exc).__name__:
                return None
            raise ProvisionError(f"Secret Manager read failed for {name}") from exc
        return response.payload.data.decode("utf-8")

    def available(self) -> list[str]:
        return [n for n in ALL_CREDENTIALS if self.get(n) is not None]


# ------------------------------------------------------------ encryption

class PyNaClSealedBox:
    """Genuine libsodium sealed box. Requires PyNaCl."""

    def __init__(self):
        try:
            from nacl.public import PublicKey, SealedBox  # noqa: F401
        except ImportError as exc:
            raise ProvisionError(
                "PyNaCl is not installed; install requirements/vault.txt or use "
                "GhCliSealedBox, which delegates encryption to the gh CLI."
            ) from exc

    def encrypt(self, public_key_b64: str, value: str) -> str:
        from nacl.public import PublicKey, SealedBox
        box = SealedBox(PublicKey(base64.b64decode(public_key_b64)))
        return base64.b64encode(box.encrypt(value.encode("utf-8"))).decode()


class GhCliSealedBox:
    """Sentinel: the gh CLI performs the sealed-box encryption itself.

    encrypt() deliberately raises. A class that returned the plaintext here,
    or base64 of it, would push an unencrypted value to GitHub while looking
    like it had encrypted something.
    """

    def encrypt(self, public_key_b64: str, value: str) -> str:
        raise ProvisionError(
            "GhCliSealedBox does not encrypt in-process; the gh CLI transport "
            "encrypts. Use GhCliTransport, not the REST transport.")


# ------------------------------------------------------------- transports

class GhCliTransport:
    """Sets secrets through ``gh secret set``.

    gh retrieves the repository public key and performs the sealed-box
    encryption, so this path needs no Python crypto dependency. The value is
    passed on stdin, never as an argv element, because argv is visible to
    other processes via the process table.
    """

    def __init__(self, runner: Callable[..., Any] = subprocess.run):
        self._run = runner

    def list_secret_names(self, repo: str) -> list[str]:
        proc = self._run(["gh", "secret", "list", "--repo", repo,
                          "--json", "name", "--jq", ".[].name"],
                         capture_output=True, text=True, check=False, timeout=60)
        if proc.returncode != 0:
            raise ProvisionError(f"cannot list secrets for {repo}")
        return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]

    def set_secret(self, repo: str, name: str, value: str) -> None:
        proc = self._run(["gh", "secret", "set", name, "--repo", repo, "--body-file", "-"],
                         input=value, capture_output=True, text=True, check=False,
                         timeout=120)
        if proc.returncode != 0:
            # stderr can echo the request; never surface it verbatim.
            raise ProvisionError(f"gh refused to set {name} on {repo}")


class RestTransport:
    """Sets secrets through the Actions REST API with an explicit sealed box."""

    def __init__(self, token_provider: Callable[[str], str], sealed_box: Any,
                 opener: Callable[..., Any] | None = None,
                 api_base: str = "https://api.github.com"):
        self._token_for = token_provider
        self._box = sealed_box
        self._api = api_base.rstrip("/")
        import urllib.request
        self._opener = opener or urllib.request.urlopen

    def _request(self, repo: str, path: str, method: str = "GET", body: dict | None = None):
        import urllib.request
        req = urllib.request.Request(
            f"{self._api}/repos/{repo}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"token {self._token_for(repo)}",
                     "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json",
                     "User-Agent": "universal-mobile-cicd-vault"})
        with self._opener(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})

    def public_key(self, repo: str) -> tuple[str, str]:
        _, data = self._request(repo, "/actions/secrets/public-key")
        return data["key_id"], data["key"]

    def list_secret_names(self, repo: str) -> list[str]:
        _, data = self._request(repo, "/actions/secrets?per_page=100")
        return [s["name"] for s in data.get("secrets", [])]

    def set_secret(self, repo: str, name: str, value: str) -> None:
        key_id, key = self.public_key(repo)
        encrypted = self._box.encrypt(key, value)
        self._request(repo, f"/actions/secrets/{name}", method="PUT",
                      body={"encrypted_value": encrypted, "key_id": key_id})


# ------------------------------------------------------------ provisioner

def validate_value(spec: CredentialSpec, value: str) -> list[str]:
    """Format-only validation. Never proves the credential works."""
    problems: list[str] = []
    if not value or not value.strip():
        problems.append(f"{spec.name}: empty")
        return problems
    if spec.kind == KIND_JSON:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            problems.append(f"{spec.name}: not valid JSON")
        else:
            if not isinstance(parsed, dict):
                problems.append(f"{spec.name}: JSON root is not an object")
            else:
                for key in spec.required_json_keys:
                    if key not in parsed:
                        problems.append(f"{spec.name}: missing JSON key {key!r}")
    elif spec.kind == KIND_PEM:
        if "-----BEGIN" not in value:
            problems.append(f"{spec.name}: not PEM-shaped")
    elif spec.kind == KIND_BASE64_FILE:
        try:
            base64.b64decode(value, validate=True)
        except Exception:
            problems.append(f"{spec.name}: not valid base64")
    return problems


@dataclasses.dataclass
class ProvisionResult:
    repository: str
    created: list[str] = dataclasses.field(default_factory=list)
    skipped_existing: list[str] = dataclasses.field(default_factory=list)
    unavailable: list[str] = dataclasses.field(default_factory=list)
    failed: list[str] = dataclasses.field(default_factory=list)
    refused: list[str] = dataclasses.field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


class Provisioner:
    def __init__(self, vault, transport, *, dry_run: bool = False,
                 max_attempts: int = 3, backoff_base: float = 0.5,
                 sleeper: Callable[[float], None] = time.sleep):
        self.vault = vault
        self.transport = transport
        self.dry_run = dry_run
        self.max_attempts = max(1, max_attempts)
        self.backoff_base = backoff_base
        self._sleep = sleeper

    def _audit(self, action: str, repo: str, name: str, outcome: str) -> None:
        # Names and outcomes only. A value never reaches this logger.
        AUDIT.info('{"action":"%s","repository":"%s","secret":"%s","outcome":"%s"}',
                   action, repo, name, outcome)

    def _set_with_retry(self, repo: str, name: str, value: str) -> None:
        last: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                self.transport.set_secret(repo, name, value)
                return
            except Exception as exc:
                last = exc
                message = str(exc).lower()
                # A permission or auth failure will not improve on retry.
                if any(tok in message for tok in
                       ("403", "401", "forbidden", "unauthorized", "refused to set")):
                    raise
                if attempt < self.max_attempts:
                    self._sleep(self.backoff_base * (2 ** (attempt - 1)))
        raise ProvisionError(f"failed to set {name} on {repo}") from last

    def provision_one(self, repo: str, names: Sequence[str], *,
                      allow_app_scoped: bool = False,
                      overwrite: bool = False) -> ProvisionResult:
        result = ProvisionResult(repository=repo)
        try:
            existing = set(self.transport.list_secret_names(repo))
        except Exception:
            # Inability to read the inventory means we cannot honour the
            # no-overwrite contract, so refuse rather than guess.
            result.failed.extend(names)
            self._audit("provision", repo, "*", "inventory_unreadable")
            return result

        for name in names:
            spec = ALL_CREDENTIALS.get(name)
            if spec is None:
                result.refused.append(name)
                self._audit("provision", repo, name, "unknown_credential")
                continue
            if spec.scope == SCOPE_APP and not allow_app_scoped:
                result.refused.append(name)
                self._audit("provision", repo, name, "refused_app_scoped")
                continue
            value = self.vault.get(name)
            if value is None:
                result.unavailable.append(name)
                self._audit("provision", repo, name, "not_in_vault")
                continue
            problems = validate_value(spec, value)
            if problems:
                result.failed.append(name)
                self._audit("provision", repo, name, "invalid_format")
                continue
            if name in existing and not overwrite:
                result.skipped_existing.append(name)
                self._audit("provision", repo, name, "exists_skipped")
                continue
            if self.dry_run:
                result.created.append(name)
                self._audit("provision", repo, name, "dry_run")
                continue
            try:
                self._set_with_retry(repo, name, value)
            except Exception:
                result.failed.append(name)
                self._audit("provision", repo, name, "set_failed")
            else:
                result.created.append(name)
                self._audit("provision", repo, name, "set")
        return result

    def bulk_provision(self, repositories: Iterable[str],
                       names: Sequence[str] | None = None, *,
                       overwrite: bool = False) -> list[ProvisionResult]:
        """Fan shared credentials out to many repositories.

        App-scoped names are rejected before any repository is touched. A
        keystore fanned across repos would let any app sign as any other, so
        this is a hard error rather than a per-repo 'refused' entry.
        """
        requested = list(names) if names else [s.name for s in SHARED_CREDENTIALS]
        offenders = [n for n in requested
                     if ALL_CREDENTIALS.get(n) and ALL_CREDENTIALS[n].scope == SCOPE_APP]
        if offenders:
            raise SecurityViolation(
                "refusing to bulk-provision app-scoped credentials across repositories: "
                + ", ".join(sorted(offenders))
                + ". Use provision_one(repo, [...], allow_app_scoped=True) for a single app."
            )
        results = []
        for repo in repositories:
            results.append(self.provision_one(repo, requested, overwrite=overwrite))
        return results

    def readiness(self) -> dict[str, Any]:
        """Which credentials the vault can supply, by NAME."""
        available = set(self.vault.available())
        shared = [s.name for s in SHARED_CREDENTIALS]
        app = [s.name for s in APP_CREDENTIALS]
        configured_but_unused = sorted(
            n for n in available if n in UNCONSUMED_CREDENTIALS)
        return {
            "shared_present": sorted(n for n in shared if n in available),
            "shared_missing": sorted(n for n in shared if n not in available),
            "app_present": sorted(n for n in app if n in available),
            "app_missing": sorted(n for n in app if n not in available),
            # Present but read by nothing: configuring these does not enable
            # their provider, and reporting them as simply "present" misleads.
            "configured_but_unused": configured_but_unused,
            "ready_for_bulk": all(n in available for n in shared),
        }


# ------------------------------------------------------- name auditing

# Edit distance below which a live name is treated as a probable typo of a
# canonical one rather than an unrelated custom secret.
TYPO_SIMILARITY = 0.72


def _similarity(a: str, b: str) -> float:
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio()


def audit_secret_names(live_names: Iterable[str],
                       *, expect: Iterable[str] | None = None) -> dict[str, Any]:
    """Compare configured secret names against the canonical set.

    This exists because a misspelled secret name fails SILENTLY: the adapter
    looks up the canonical name, finds nothing, and reports the credential as
    absent. Nothing errors, nothing is logged as wrong, and the deploy simply
    never runs. A real instance was found on 2026-12-13 -
    HUWAEI_SERVICES_ACCOUNT_JSON, two typos away from
    HUAWEI_SERVICE_ACCOUNT_JSON ("HUWAEI" transposes A/W, "SERVICES" adds an
    S) - which the Huawei adapter would have treated as "no credential
    configured" indefinitely.

    Reports NAMES only; no value is read.
    """
    live = sorted({n for n in live_names if n})
    canonical = set(ALL_CREDENTIALS)
    expected = sorted(expect) if expect is not None else [s.name for s in SHARED_CREDENTIALS]

    aliases_used = [{"configured": n, "satisfies": CREDENTIAL_ALIASES[n]}
                    for n in live if n in CREDENTIAL_ALIASES]
    recognised = [n for n in live if n in canonical or n in CREDENTIAL_ALIASES]
    unrecognised = [n for n in live if n not in canonical and n not in CREDENTIAL_ALIASES]
    effective = set(live) | {a["satisfies"] for a in aliases_used}

    probable_typos: list[dict[str, Any]] = []
    unknown: list[str] = []
    for name in unrecognised:
        best, score = None, 0.0
        for candidate in canonical:
            if candidate in effective:
                # Already configured (directly or via alias): not a typo OF it.
                continue
            ratio = _similarity(name, candidate)
            if ratio > score:
                best, score = candidate, ratio
        if best is not None and score >= TYPO_SIMILARITY:
            probable_typos.append({"configured": name, "probable_intent": best,
                                   "similarity": round(score, 3)})
        else:
            unknown.append(name)

    missing = [n for n in expected if n not in effective]
    return {
        "recognised": recognised,
        "aliases_used": aliases_used,
        "probable_typos": probable_typos,
        "unknown": unknown,
        "missing_expected": missing,
        "clean": not probable_typos,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: audit the secret names configured on a repository."""
    import argparse
    ap = argparse.ArgumentParser(description="Audit GitHub secret NAMES against the canonical set.")
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--expect", choices=("shared", "app", "all"), default="shared")
    args = ap.parse_args(argv)

    transport = GhCliTransport()
    try:
        live = transport.list_secret_names(args.repo)
    except ProvisionError as exc:
        print(f"::error::{exc}")
        return 2

    expect = {
        "shared": [s.name for s in SHARED_CREDENTIALS],
        "app": [s.name for s in APP_CREDENTIALS],
        "all": list(ALL_CREDENTIALS),
    }[args.expect]

    report = audit_secret_names(live, expect=expect)
    print(f"{args.repo}: {len(report['recognised'])} recognised, "
          f"{len(report['missing_expected'])} expected-but-missing")
    for item in report["probable_typos"]:
        print(f"  ::error::MISSPELLED  {item['configured']}"
              f"  -> probably meant {item['probable_intent']}"
              f"  (similarity {item['similarity']})")
    for a in report["aliases_used"]:
        print(f"  ::notice::{a['configured']} accepted as alias for {a['satisfies']}")
    for name in report["unknown"]:
        print(f"  ::notice::unrecognised (not a canonical platform name): {name}")
    for name in report["missing_expected"]:
        print(f"  missing: {name}")
    return 1 if report["probable_typos"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
