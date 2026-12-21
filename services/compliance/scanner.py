#!/usr/bin/env python3
"""Phase 12 - store compliance scanner.

Reads what an app ACTUALLY declares and depends on - AndroidManifest.xml,
Info.plist, pubspec.yaml, the presence of PrivacyInfo.xcprivacy - and reports
policy findings per store as PASS / FAIL / WARNING / HUMAN_REVIEW_REQUIRED.

Scope, stated plainly
---------------------
This finds mismatches between declarations and code. It cannot know what the
app does with data at runtime, so it never *writes* a Data Safety form or an
App Privacy answer, and it never marks a declaration as correct. Anything that
depends on intent - is this exact-alarm use legitimate, is location shared off
device - is HUMAN_REVIEW_REQUIRED, never PASS. A compliance finding blocks the
affected store submission only; it never blocks building or other stores.

Every finding carries the evidence file it came from, so a reviewer can check
the claim rather than trust it. Rules are data (RULES_VERSION), so a policy
change is a reviewed edit to a table, not a code change scattered through
conditionals.
"""
from __future__ import annotations

import dataclasses
import json
import pathlib
import plistlib
import re
from typing import Any

RULES_VERSION = "2026-12-21"

PASS, FAIL, WARNING, HUMAN = "PASS", "FAIL", "WARNING", "HUMAN_REVIEW_REQUIRED"
SEVERITY_ORDER = {FAIL: 0, HUMAN: 1, WARNING: 2, PASS: 3}

# Android permissions that Google Play gates behind a Play Console declaration
# or restricts to specific app categories. Presence alone is not a violation;
# it is a declaration the operator must make, so these are HUMAN_REVIEW.
PLAY_RESTRICTED_PERMISSIONS = {
    "SCHEDULE_EXACT_ALARM": "exact-alarm declaration; restricted to alarm/clock/calendar-class "
                            "apps and denied by default on Android 14+",
    "USE_EXACT_ALARM": "exact-alarm declaration; restricted to alarm/clock/calendar apps",
    "FOREGROUND_SERVICE_MEDIA_PLAYBACK": "foreground service type declaration in Play Console",
    "FOREGROUND_SERVICE_LOCATION": "foreground service type declaration in Play Console",
    "ACCESS_BACKGROUND_LOCATION": "background location declaration and video review",
    "READ_SMS": "SMS/Call Log permission declaration",
    "READ_CALL_LOG": "SMS/Call Log permission declaration",
    "MANAGE_EXTERNAL_STORAGE": "All files access declaration",
    "QUERY_ALL_PACKAGES": "package visibility declaration",
    "REQUEST_INSTALL_PACKAGES": "install-packages declaration",
}

# Permissions with no effect on current Android that Play's pre-launch report
# and reviewers still flag.
OBSOLETE_PERMISSIONS = {
    "WRITE_EXTERNAL_STORAGE": "no effect on API 30+; scope with maxSdkVersion or remove",
}

# Data categories implied by a permission, for the Data Safety form. Implied,
# not proven: the operator still decides whether the data leaves the device.
PERMISSION_DATA_SAFETY = {
    "ACCESS_FINE_LOCATION": "Location (precise)",
    "ACCESS_COARSE_LOCATION": "Location (approximate)",
    "RECORD_AUDIO": "Audio (voice or sound recordings)",
    "READ_MEDIA_IMAGES": "Photos",
    "READ_CONTACTS": "Contacts",
    "CAMERA": "Photos and videos",
}

# Flutter plugin -> iOS usage-description keys it can require. A plugin may
# use only some features, so a missing key is HUMAN_REVIEW, not FAIL: the
# reviewer confirms whether the code path is reachable.
PLUGIN_IOS_USAGE_KEYS = {
    "image_picker": ("NSPhotoLibraryUsageDescription", "NSCameraUsageDescription"),
    "geolocator": ("NSLocationWhenInUseUsageDescription",),
    "speech_to_text": ("NSSpeechRecognitionUsageDescription", "NSMicrophoneUsageDescription"),
    "record": ("NSMicrophoneUsageDescription",),
    "camera": ("NSCameraUsageDescription",),
    "contacts_service": ("NSContactsUsageDescription",),
    "flutter_contacts": ("NSContactsUsageDescription",),
    "local_auth": ("NSFaceIDUsageDescription",),
    "gal": ("NSPhotoLibraryAddUsageDescription",),
    "health": ("NSHealthShareUsageDescription",),
    "app_tracking_transparency": ("NSUserTrackingUsageDescription",),
}

# SDK families that collect data and must appear in Data Safety / App Privacy.
DATA_COLLECTING_SDKS = {
    "firebase_analytics": "analytics / app interactions",
    "firebase_crashlytics": "crash logs and diagnostics",
    "firebase_performance": "performance diagnostics",
    "firebase_messaging": "device or other IDs (push token)",
    "firebase_auth": "user IDs and account info",
    "google_sign_in": "user IDs, name, email",
    "sign_in_with_apple": "user IDs, email",
    "purchases_flutter": "purchase history",
    "in_app_purchase": "purchase history",
    "sentry_flutter": "crash logs and diagnostics",
    "amplitude_flutter": "analytics",
    "mixpanel_flutter": "analytics",
}

ADS_SDKS = {"google_mobile_ads", "applovin_max", "unity_ads_plugin",
            "facebook_audience_network", "ironsource_mediation"}

# Plugins whose iOS implementation uses Apple "required reason" APIs
# (UserDefaults, file timestamps, system boot time, disk space). Their
# presence makes a PrivacyInfo.xcprivacy mandatory for App Store upload.
REQUIRED_REASON_PLUGINS = {"shared_preferences", "firebase_core", "path_provider",
                           "package_info_plus", "connectivity_plus", "sqflite",
                           "device_info_plus"}

THIRD_PARTY_LOGIN = {"google_sign_in", "flutter_facebook_auth", "twitter_login"}


@dataclasses.dataclass
class Finding:
    store: str
    rule: str
    status: str
    message: str
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _android_permissions(manifest: pathlib.Path) -> list[str]:
    if not manifest.is_file():
        return []
    text = manifest.read_text(encoding="utf-8", errors="replace")
    perms = re.findall(r'android:name="android\.permission\.([A-Z_]+)"', text)
    # uses-permission entries only, not <permission> definitions
    return sorted(set(perms))


def _ios_plist(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return plistlib.loads(path.read_bytes())
    except Exception:
        return {}


def _pubspec_deps(pubspec: pathlib.Path) -> set[str]:
    if not pubspec.is_file():
        return set()
    try:
        import yaml
        doc = yaml.safe_load(pubspec.read_text(encoding="utf-8")) or {}
    except Exception:
        return set()
    deps = doc.get("dependencies") or {}
    return set(deps) if isinstance(deps, dict) else set()


def scan(app_root: str | pathlib.Path) -> dict[str, Any]:
    root = pathlib.Path(app_root)
    manifest = root / "android/app/src/main/AndroidManifest.xml"
    plist_path = root / "ios/Runner/Info.plist"
    pubspec = root / "pubspec.yaml"
    privacy_manifest = next(iter(root.glob("ios/**/PrivacyInfo.xcprivacy")), None)

    perms = _android_permissions(manifest)
    plist = _ios_plist(plist_path)
    deps = _pubspec_deps(pubspec)
    has_ios = (root / "ios").is_dir()
    has_android = (root / "android").is_dir()
    findings: list[Finding] = []

    m_ev = "android/app/src/main/AndroidManifest.xml"
    p_ev = "ios/Runner/Info.plist"

    # ---- Google Play ------------------------------------------------------
    if has_android:
        for perm in perms:
            if perm in PLAY_RESTRICTED_PERMISSIONS:
                findings.append(Finding(
                    "google_play", "restricted_permission", HUMAN,
                    f"{perm} requires a {PLAY_RESTRICTED_PERMISSIONS[perm]}", m_ev))
            if perm in OBSOLETE_PERMISSIONS:
                findings.append(Finding(
                    "google_play", "obsolete_permission", WARNING,
                    f"{perm}: {OBSOLETE_PERMISSIONS[perm]}", m_ev))
        implied = sorted({PERMISSION_DATA_SAFETY[p] for p in perms if p in PERMISSION_DATA_SAFETY})
        if implied:
            findings.append(Finding(
                "google_play", "data_safety_permissions", HUMAN,
                "Data Safety must account for: " + ", ".join(implied)
                + " (declare whether collected, shared, and purpose)", m_ev))

    # ---- SDK data collection (both stores) --------------------------------
    collecting = sorted(d for d in deps if d in DATA_COLLECTING_SDKS)
    if collecting:
        detail = "; ".join(f"{d}: {DATA_COLLECTING_SDKS[d]}" for d in collecting)
        for store in ("google_play", "app_store"):
            findings.append(Finding(
                store, "sdk_data_collection", HUMAN,
                f"data-collecting SDKs must be declared ({detail})", "pubspec.yaml"))
    ads = sorted(deps & ADS_SDKS)
    findings.append(Finding(
        "google_play", "ads_declaration", HUMAN if ads else PASS,
        f"ads SDKs present: {ads}; declare 'contains ads'" if ads
        else "no ads SDK dependency detected; declaration 'no ads' is consistent",
        "pubspec.yaml"))

    # ---- Apple ------------------------------------------------------------
    if has_ios:
        for plugin, keys in PLUGIN_IOS_USAGE_KEYS.items():
            if plugin not in deps:
                continue
            missing = [k for k in keys if not plist.get(k)]
            if missing:
                findings.append(Finding(
                    "app_store", "usage_description", HUMAN,
                    f"{plugin} can require {', '.join(missing)}, absent from Info.plist; "
                    "App Review rejects a permission prompt with no purpose string", p_ev))
        for key, value in plist.items():
            if key.endswith("UsageDescription") and (not isinstance(value, str)
                                                    or len(value.strip()) < 10):
                findings.append(Finding(
                    "app_store", "usage_description_quality", FAIL,
                    f"{key} is empty or too short to state a purpose", p_ev))

        rr = sorted(deps & REQUIRED_REASON_PLUGINS)
        if rr and privacy_manifest is None:
            findings.append(Finding(
                "app_store", "privacy_manifest", FAIL,
                f"no PrivacyInfo.xcprivacy, but {', '.join(rr)} use required-reason APIs; "
                "App Store Connect rejects uploads missing declared reasons", "ios/"))
        elif privacy_manifest is not None:
            findings.append(Finding("app_store", "privacy_manifest", PASS,
                                    "PrivacyInfo.xcprivacy present",
                                    str(privacy_manifest.relative_to(root))))

        login = sorted(deps & THIRD_PARTY_LOGIN)
        if login:
            ok = "sign_in_with_apple" in deps
            findings.append(Finding(
                "app_store", "sign_in_with_apple", PASS if ok else FAIL,
                f"third-party login {login} " + ("is paired with Sign in with Apple"
                                                 if ok else "requires Sign in with Apple (Guideline 4.8)"),
                "pubspec.yaml"))

        if "ITSAppUsesNonExemptEncryption" not in plist:
            findings.append(Finding(
                "app_store", "export_compliance", WARNING,
                "ITSAppUsesNonExemptEncryption unset; every upload will prompt for export "
                "compliance and block automated TestFlight distribution", p_ev))

    findings.sort(key=lambda f: (SEVERITY_ORDER[f.status], f.store, f.rule))
    by_store: dict[str, str] = {}
    for f in findings:
        current = by_store.get(f.store, PASS)
        if SEVERITY_ORDER[f.status] < SEVERITY_ORDER[current]:
            by_store[f.store] = f.status
        else:
            by_store.setdefault(f.store, current)
    return {
        "rules_version": RULES_VERSION,
        "app_root": str(root),
        "android_permissions": perms,
        "dependencies_scanned": len(deps),
        "store_status": by_store,
        # A store with any FAIL or HUMAN_REVIEW finding may not be submitted to
        # production automatically. Building and other stores are unaffected.
        "submission_blocked": {s: st in (FAIL, HUMAN) for s, st in by_store.items()},
        "findings": [f.to_dict() for f in findings],
    }


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("app_root")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = scan(args.app_root)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"rules {report['rules_version']} | stores: {report['store_status']}")
        for f in report["findings"]:
            print(f"  [{f['status']:22s}] {f['store']:12s} {f['rule']:26s} {f['message']}")
    return 1 if any(s == FAIL for s in report["store_status"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
