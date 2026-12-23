#!/usr/bin/env python3
"""Phase 6B - iOS project readiness and Apple signing validation.

Everything here runs on any OS. It answers the questions that must be settled
*before* a macOS runner is paid for: is this repository actually iOS-buildable,
do the certificate and profile match the app, and has either expired. Burning
a macOS runner minute to discover a profile expired last week is the waste
this module exists to prevent.

What it deliberately does NOT do
--------------------------------
It does not build. ``flutter build ipa`` requires Xcode, which exists only on
macOS; the build itself belongs in ``.github/workflows/build-ios-ipa.yml`` on a
macOS runner. Nothing here simulates an IPA, and no function returns a
"signed" result without a real file to inspect.

The .mobileprovision format trap
--------------------------------
A ``.mobileprovision`` is NOT a plist. It is a CMS (PKCS#7) *signed* container
whose payload happens to be a plist. Feeding one to a plist parser fails on
the DER wrapper, and the usual workaround - regex for ``<plist`` and slice to
``</plist>`` - is what most scripts do. That substring scan is used here as a
fallback, but it is a fallback: ``openssl cms -verify -noverify`` extracts the
payload properly and is tried first, because a profile containing the literal
text ``</plist>`` inside a string value would truncate the naive scan.
"""
from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
import logging
import os
import pathlib
import plistlib
import re
import shutil
import subprocess
from typing import Any, Iterable, Sequence

LOG = logging.getLogger("ios.signing")

DISTRIBUTION_APP_STORE = "app-store"
DISTRIBUTION_AD_HOC = "ad-hoc"
DISTRIBUTION_ENTERPRISE = "enterprise"
DISTRIBUTION_DEVELOPMENT = "development"

# Warn this far ahead of expiry. Apple distribution certificates last a year
# and profiles a year; a fortnight is enough notice to rotate without a
# scramble, and short enough not to cry wolf.
EXPIRY_WARN_DAYS = 14


class SigningError(Exception):
    pass


# --------------------------------------------------------- project readiness

@dataclasses.dataclass
class IosProjectReport:
    project_root: str
    has_ios_dir: bool = False
    has_xcodeproj: bool = False
    has_xcworkspace: bool = False
    has_podfile: bool = False
    has_podfile_lock: bool = False
    has_info_plist: bool = False
    bundle_id: str | None = None
    extension_bundle_ids: list[str] = dataclasses.field(default_factory=list)
    deployment_target: str | None = None
    flutter_constraint: str | None = None
    uses_manual_signing: bool | None = None
    blockers: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)

    @property
    def buildable(self) -> bool:
        return not self.blockers

    def to_dict(self) -> dict[str, Any]:
        return {**dataclasses.asdict(self), "buildable": self.buildable}


def _pbxproj_values(text: str, key: str) -> list[str]:
    return [v.strip('"') for v in re.findall(rf"{key}\s*=\s*([^;\s]+);", text)
            if "$(" not in v]


def inspect_ios_project(app_root: str | os.PathLike) -> IosProjectReport:
    """Decide whether a Flutter app is genuinely iOS-buildable.

    Not every Flutter repository is. A web-only or Android-only app may have no
    ios/ directory at all, and dispatching it to a macOS runner wastes the most
    expensive minutes GitHub sells.
    """
    root = pathlib.Path(app_root)
    rep = IosProjectReport(project_root=str(root))

    pubspec = root / "pubspec.yaml"
    if not pubspec.is_file():
        rep.blockers.append("no pubspec.yaml: not a Flutter project")
        return rep
    try:
        text = pubspec.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^\s*flutter:\s*['\"]?([^\s'\"]+)", text, re.M)
        if m and any(c in m.group(1) for c in "<>=^0123456789"):
            rep.flutter_constraint = m.group(1)
    except OSError:
        pass

    ios = root / "ios"
    rep.has_ios_dir = ios.is_dir()
    if not rep.has_ios_dir:
        rep.blockers.append("no ios/ directory: this app has no iOS target")
        return rep

    rep.has_xcodeproj = (ios / "Runner.xcodeproj").is_dir()
    rep.has_xcworkspace = (ios / "Runner.xcworkspace").is_dir()
    rep.has_podfile = (ios / "Podfile").is_file()
    rep.has_podfile_lock = (ios / "Podfile.lock").is_file()
    rep.has_info_plist = (ios / "Runner" / "Info.plist").is_file()

    if not rep.has_xcodeproj:
        rep.blockers.append("ios/Runner.xcodeproj is missing")
    if not rep.has_info_plist:
        rep.warnings.append("ios/Runner/Info.plist not found at the usual path")
    if rep.has_podfile and not rep.has_podfile_lock:
        # Not fatal: `pod install` runs in CI. But an unlocked Podfile means
        # the build resolves fresh versions and is not reproducible.
        rep.warnings.append("Podfile without Podfile.lock: iOS deps are unpinned")
    if not rep.has_podfile:
        rep.warnings.append("no Podfile: plugin-free project, or pod install never ran")

    pbx = ios / "Runner.xcodeproj" / "project.pbxproj"
    if pbx.is_file():
        content = pbx.read_text(encoding="utf-8", errors="replace")
        ids = _pbxproj_values(content, "PRODUCT_BUNDLE_IDENTIFIER")
        if ids:
            # Extensions declare bundle ids as suffixes of the app's, so the
            # shortest is the app itself. Same rule as the Flutter detector.
            rep.bundle_id = min(ids, key=len)
            rep.extension_bundle_ids = sorted(set(ids) - {rep.bundle_id})
        else:
            rep.blockers.append("no PRODUCT_BUNDLE_IDENTIFIER in project.pbxproj")
        targets = _pbxproj_values(content, "IPHONEOS_DEPLOYMENT_TARGET")
        if targets:
            rep.deployment_target = min(targets, key=lambda v: float(v) if
                                        v.replace(".", "", 1).isdigit() else 99)
        styles = _pbxproj_values(content, "CODE_SIGN_STYLE")
        if styles:
            rep.uses_manual_signing = any(s == "Manual" for s in styles)
            if not rep.uses_manual_signing:
                rep.warnings.append(
                    "CODE_SIGN_STYLE is Automatic; CI signing needs Manual plus an "
                    "explicit profile, or xcodebuild will try to talk to an Xcode account")
    else:
        rep.blockers.append("ios/Runner.xcodeproj/project.pbxproj is unreadable")

    return rep


# ----------------------------------------------- provisioning profile parsing

@dataclasses.dataclass
class ProvisioningProfile:
    name: str
    uuid: str
    team_ids: list[str]
    app_id: str                      # e.g. ABC123.com.example.app
    bundle_id: str                   # the part after the team prefix
    expires_at: dt.datetime | None
    distribution: str
    certificate_fingerprints: list[str]
    provisioned_devices: int

    @property
    def expired(self) -> bool:
        if self.expires_at is None:
            return False
        return self.expires_at <= dt.datetime.now(dt.timezone.utc)

    @property
    def days_until_expiry(self) -> int | None:
        if self.expires_at is None:
            return None
        return (self.expires_at - dt.datetime.now(dt.timezone.utc)).days

    def matches_bundle_id(self, candidate: str) -> bool:
        """Honour wildcard App IDs, which are legal and common."""
        if self.bundle_id == "*":
            return True
        if self.bundle_id.endswith(".*"):
            return candidate.startswith(self.bundle_id[:-1])
        return self.bundle_id == candidate

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["expires_at"] = self.expires_at.isoformat() if self.expires_at else None
        d["expired"] = self.expired
        d["days_until_expiry"] = self.days_until_expiry
        return d


def _extract_plist_payload(raw: bytes) -> bytes:
    """Pull the plist out of a CMS-signed .mobileprovision.

    openssl first: it parses the PKCS#7 structure properly. -noverify is
    correct here and not a shortcut - we are reading metadata Apple already
    signed, not establishing trust, and the signer chain is Apple's own root
    which may not be in the local trust store.
    """
    if shutil.which("openssl"):
        try:
            proc = subprocess.run(
                ["openssl", "cms", "-inform", "DER", "-verify", "-noverify"],
                input=raw, capture_output=True, timeout=60)
            if proc.returncode == 0 and proc.stdout.lstrip().startswith(b"<?xml"):
                return proc.stdout
        except (OSError, subprocess.SubprocessError):
            pass
    # Fallback substring scan. Works for virtually every real profile, but can
    # truncate if a string value contains the literal "</plist>", which is why
    # it is second.
    start = raw.find(b"<?xml")
    end = raw.rfind(b"</plist>")
    if start == -1 or end == -1:
        raise SigningError("no plist payload found in profile (not a .mobileprovision?)")
    return raw[start:end + len(b"</plist>")]


def parse_provisioning_profile(path: str | os.PathLike) -> ProvisioningProfile:
    raw = pathlib.Path(path).read_bytes()
    payload = _extract_plist_payload(raw)
    try:
        doc = plistlib.loads(payload)
    except Exception as exc:
        raise SigningError(f"profile plist is unreadable: {type(exc).__name__}") from exc

    entitlements = doc.get("Entitlements") or {}
    app_id = entitlements.get("application-identifier") or doc.get("AppIDName") or ""
    team_ids = list(doc.get("TeamIdentifier") or [])
    bundle_id = app_id
    if team_ids and app_id.startswith(f"{team_ids[0]}."):
        bundle_id = app_id[len(team_ids[0]) + 1:]
    elif "." in app_id:
        bundle_id = app_id.split(".", 1)[1]

    expires = doc.get("ExpirationDate")
    if isinstance(expires, dt.datetime) and expires.tzinfo is None:
        expires = expires.replace(tzinfo=dt.timezone.utc)

    devices = doc.get("ProvisionedDevices")
    if doc.get("ProvisionsAllDevices"):
        distribution = DISTRIBUTION_ENTERPRISE
    elif devices:
        distribution = (DISTRIBUTION_DEVELOPMENT
                        if entitlements.get("get-task-allow") else DISTRIBUTION_AD_HOC)
    else:
        distribution = DISTRIBUTION_APP_STORE

    fingerprints = []
    for cert in doc.get("DeveloperCertificates") or []:
        if isinstance(cert, bytes):
            import hashlib
            fingerprints.append(hashlib.sha1(cert).hexdigest().upper())

    return ProvisioningProfile(
        name=str(doc.get("Name") or ""),
        uuid=str(doc.get("UUID") or ""),
        team_ids=team_ids,
        app_id=app_id,
        bundle_id=bundle_id,
        expires_at=expires if isinstance(expires, dt.datetime) else None,
        distribution=distribution,
        certificate_fingerprints=fingerprints,
        provisioned_devices=len(devices or []),
    )


# ------------------------------------------------------ certificate checking

@dataclasses.dataclass
class DistributionCertificate:
    subject: str
    common_name: str
    team_id: str | None
    not_after: dt.datetime | None
    sha1: str | None

    @property
    def expired(self) -> bool:
        if self.not_after is None:
            return False
        return self.not_after <= dt.datetime.now(dt.timezone.utc)

    @property
    def days_until_expiry(self) -> int | None:
        if self.not_after is None:
            return None
        return (self.not_after - dt.datetime.now(dt.timezone.utc)).days

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["not_after"] = self.not_after.isoformat() if self.not_after else None
        d["expired"] = self.expired
        d["days_until_expiry"] = self.days_until_expiry
        return d


def inspect_p12(path: str | os.PathLike, password: str) -> DistributionCertificate:
    """Read a .p12 distribution certificate without installing it.

    Uses the pinned `cryptography` package rather than shelling to openssl,
    because openssl 3.x rejects the legacy RC2-40-CBC encryption that Keychain
    Access still produces unless -legacy is passed, and that flag is absent on
    some builds. Reading in-process sidesteps the whole problem.
    """
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.hazmat.primitives import hashes

    data = pathlib.Path(path).read_bytes()
    try:
        _key, cert, _extra = pkcs12.load_key_and_certificates(
            data, password.encode() if password else None)
    except Exception as exc:
        raise SigningError(
            f"cannot open .p12 ({type(exc).__name__}); wrong password or corrupt file"
        ) from exc
    if cert is None:
        raise SigningError(".p12 contains no certificate")

    subject = cert.subject.rfc4514_string()
    cn = ""
    ou = None
    for attr in cert.subject:
        name = attr.oid._name
        if name == "commonName":
            cn = str(attr.value)
        elif name == "organizationalUnitName":
            ou = str(attr.value)

    not_after = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after
    if not_after.tzinfo is None:
        not_after = not_after.replace(tzinfo=dt.timezone.utc)

    return DistributionCertificate(
        subject=subject, common_name=cn, team_id=ou, not_after=not_after,
        sha1=cert.fingerprint(hashes.SHA1()).hex().upper(),
    )


# -------------------------------------------------------- combined readiness

def signing_readiness(*, bundle_id: str, team_id: str | None = None,
                      profile: ProvisioningProfile | None = None,
                      certificate: DistributionCertificate | None = None,
                      distribution: str = DISTRIBUTION_APP_STORE,
                      warn_days: int = EXPIRY_WARN_DAYS) -> dict[str, Any]:
    """Can this app actually be signed? Blockers vs warnings, before any build."""
    blockers: list[str] = []
    warnings: list[str] = []

    if profile is None:
        blockers.append("no provisioning profile supplied")
    else:
        if not profile.matches_bundle_id(bundle_id):
            blockers.append(
                f"profile is for {profile.bundle_id!r}, app bundle id is {bundle_id!r}")
        if profile.expired:
            blockers.append(f"provisioning profile expired on {profile.expires_at}")
        elif profile.days_until_expiry is not None and profile.days_until_expiry <= warn_days:
            warnings.append(f"profile expires in {profile.days_until_expiry} day(s)")
        if profile.distribution != distribution:
            blockers.append(
                f"profile is a {profile.distribution!r} profile but {distribution!r} "
                f"was requested; App Store upload needs an app-store profile")
        if team_id and profile.team_ids and team_id not in profile.team_ids:
            blockers.append(
                f"APPLE_TEAM_ID {team_id!r} is not among the profile's teams "
                f"{profile.team_ids}")

    if certificate is None:
        blockers.append("no distribution certificate supplied")
    else:
        if certificate.expired:
            blockers.append(f"distribution certificate expired on {certificate.not_after}")
        elif (certificate.days_until_expiry is not None
              and certificate.days_until_expiry <= warn_days):
            warnings.append(
                f"certificate expires in {certificate.days_until_expiry} day(s)")
        if team_id and certificate.team_id and certificate.team_id != team_id:
            blockers.append(
                f"certificate OU {certificate.team_id!r} != APPLE_TEAM_ID {team_id!r}")

    if profile and certificate and profile.certificate_fingerprints and certificate.sha1:
        if certificate.sha1 not in profile.certificate_fingerprints:
            blockers.append(
                "the supplied certificate is not one of the certificates embedded in "
                "the provisioning profile; xcodebuild will fail to find a signing identity")

    return {"ready": not blockers, "blockers": blockers, "warnings": warnings,
            "bundle_id": bundle_id, "distribution": distribution}


# Credential names this subsystem reads. Both spellings of the ASC key are
# accepted: the platform vault declares APP_STORE_CONNECT_API_KEY while the
# iOS brief names APP_STORE_CONNECT_API_KEY_P8, and a silent mismatch here
# would look exactly like an absent credential.
ASC_KEY_ALIASES = ("APP_STORE_CONNECT_API_KEY_P8", "APP_STORE_CONNECT_API_KEY")
REQUIRED_APPLE_CREDENTIALS = (
    "APPLE_TEAM_ID",
    "APP_STORE_CONNECT_KEY_ID",
    "APP_STORE_CONNECT_ISSUER_ID",
    "APP_STORE_CONNECT_API_KEY_P8",
    "APPLE_DISTRIBUTION_CERTIFICATE_P12_BASE64",
    "APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD",
)


def credential_readiness(env: dict[str, str] | None = None) -> dict[str, Any]:
    env = env if env is not None else os.environ
    present, missing, aliased = [], [], []
    for name in REQUIRED_APPLE_CREDENTIALS:
        if env.get(name):
            present.append(name)
            continue
        alias_options = {
            "APP_STORE_CONNECT_API_KEY_P8": ASC_KEY_ALIASES,
            # The operator stored the .p12 password as IOS_P12_PASSWORD.
            "APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD": ("IOS_P12_PASSWORD",),
        }
        if name in alias_options:
            alt = next((a for a in alias_options[name] if env.get(a)), None)
            if alt:
                present.append(name)
                aliased.append({"canonical": name, "found_as": alt})
                continue
        missing.append(name)
    return {"present": present, "missing": missing, "aliases_used": aliased,
            "ready": not missing}
