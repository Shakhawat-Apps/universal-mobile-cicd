#!/usr/bin/env python3
"""Phase 3 - universal Flutter project detector.

Walks an arbitrary checkout and reports every Flutter application in it, with
the metadata the onboarding engine needs. Pure filesystem inspection: it reads,
never writes, and never executes the project's own tooling.

Why this exists: the onboarding engine must work on repositories it has never
seen, which do not share one folder layout. A single app at the root, an app in
a subdirectory, and a monorepo with several apps all have to be handled without
being told which shape to expect.

What makes a directory a Flutter APPLICATION (as opposed to a package or
plugin): a pubspec.yaml whose dependencies include flutter AND which has at
least one platform directory (android/ or ios/). A pure Dart package has no
platform directory; a plugin has platform directories but declares a
`flutter.plugin` section, so both are reported with kind != "app" and are not
onboarded as buildable apps.

Deliberately dependency-free beyond PyYAML, already pinned by the platform.

Usage
-----
  python scripts/detect_flutter_apps.py <repo-root> [--format json|yaml|table]
  python scripts/detect_flutter_apps.py <repo-root> --require-app

Exit codes: 0 = detection ran, 1 = --require-app given and no app found,
2 = root missing.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

import yaml

# Directories that never contain a first-party app and are expensive to walk.
SKIP_DIRS = {
    ".git", ".dart_tool", "build", "node_modules", ".idea", ".vscode",
    ".gradle", "Pods", ".symlinks", ".plugin_symlinks", "__pycache__",
    ".fvm", ".token-optimizer", "ephemeral",
}

MAX_DEPTH = 4  # a Flutter app nested deeper than this is not a normal layout


def _read_yaml(path: pathlib.Path):
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None


def _android_application_id(app_dir: pathlib.Path) -> str | None:
    """Read applicationId from Gradle, then fall back to the manifest package.

    Checked in build.gradle.kts before build.gradle because a project migrated
    to Kotlin DSL usually leaves the old Groovy file behind, and reading the
    stale one yields a wrong id.
    """
    for rel in ("android/app/build.gradle.kts", "android/app/build.gradle"):
        gradle = app_dir / rel
        if not gradle.is_file():
            continue
        text = gradle.read_text(encoding="utf-8", errors="replace")
        # applicationId = "x"  (kts)  |  applicationId "x"  (groovy)
        m = re.search(r"""applicationId\s*=?\s*["']([A-Za-z0-9_.]+)["']""", text)
        if m:
            return m.group(1)
        # Flavors or a resolved namespace are the next best signal.
        m = re.search(r"""namespace\s*=?\s*["']([A-Za-z0-9_.]+)["']""", text)
        if m:
            return m.group(1)
    manifest = app_dir / "android/app/src/main/AndroidManifest.xml"
    if manifest.is_file():
        m = re.search(
            r"""package\s*=\s*["']([A-Za-z0-9_.]+)["']""",
            manifest.read_text(encoding="utf-8", errors="replace"),
        )
        if m:
            return m.group(1)
    return None


def _ios_bundle_id(app_dir: pathlib.Path) -> str | None:
    pbxproj = app_dir / "ios/Runner.xcodeproj/project.pbxproj"
    if not pbxproj.is_file():
        return None
    text = pbxproj.read_text(encoding="utf-8", errors="replace")
    ids = re.findall(r"PRODUCT_BUNDLE_IDENTIFIER\s*=\s*([^;\s]+);", text)
    # Extension targets add their own bundle ids as suffixes of the app's
    # (e.g. com.x.app.NotificationService). The shortest value is the app
    # itself, so extensions cannot be mistaken for the main bundle id.
    cleaned = [i.strip('"') for i in ids if "$(" not in i]
    if not cleaned:
        return None
    return min(cleaned, key=len)


def _ios_extension_targets(app_dir: pathlib.Path) -> list[str]:
    """Widget / notification extensions, which need their own profiles."""
    pbxproj = app_dir / "ios/Runner.xcodeproj/project.pbxproj"
    if not pbxproj.is_file():
        return []
    text = pbxproj.read_text(encoding="utf-8", errors="replace")
    ids = {i.strip('"') for i in re.findall(
        r"PRODUCT_BUNDLE_IDENTIFIER\s*=\s*([^;\s]+);", text) if "$(" not in i}
    if not ids:
        return []
    base = min(ids, key=len)
    return sorted(i for i in ids if i != base)


def _flavors(app_dir: pathlib.Path) -> list[str]:
    for rel in ("android/app/build.gradle.kts", "android/app/build.gradle"):
        gradle = app_dir / rel
        if not gradle.is_file():
            continue
        text = gradle.read_text(encoding="utf-8", errors="replace")
        # Brace-count the productFlavors body. A non-greedy regex stops at
        # the FIRST nested closing brace -- the end of the first flavour --
        # and silently drops every flavour declared after it.
        start = re.search(r"productFlavors\s*\{", text)
        if not start:
            continue
        depth, end = 0, None
        for j in range(start.end() - 1, len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
        if end is None:
            continue
        body = text[start.end():end]
        # A flavour is any key that opens a nested block, at any indent.
        names = re.findall(
            r"(?:^|\n)\s*(?:create\(\s*)?[\"']?([A-Za-z][A-Za-z0-9_]*)[\"']?\s*\)?\s*\{",
            body)
        noise = {"dimension", "applicationId", "versionName", "versionCode",
                 "resValue", "manifestPlaceholders", "signingConfig"}
        return sorted({n for n in names if n not in noise})
    return []


def classify(pubspec: dict) -> str:
    deps = pubspec.get("dependencies") or {}
    if not isinstance(deps, dict) or "flutter" not in deps:
        return "dart_package"
    flutter_section = pubspec.get("flutter") or {}
    if isinstance(flutter_section, dict) and "plugin" in flutter_section:
        return "flutter_plugin"
    return "app"


def detect(root: pathlib.Path) -> list[dict]:
    """Every Flutter project under root, shallowest first."""
    found: list[dict] = []
    root = root.resolve()

    for pubspec_path in sorted(root.rglob("pubspec.yaml")):
        rel_parts = pubspec_path.relative_to(root).parts[:-1]
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if len(rel_parts) > MAX_DEPTH:
            continue

        pubspec = _read_yaml(pubspec_path)
        if pubspec is None:
            found.append({
                "project_root": "/".join(rel_parts) or ".",
                "kind": "unreadable_pubspec",
                "errors": ["pubspec.yaml is not valid YAML"],
            })
            continue

        app_dir = pubspec_path.parent
        kind = classify(pubspec)
        has_android = (app_dir / "android").is_dir()
        has_ios = (app_dir / "ios").is_dir()

        # A package or plugin is reported but is not a buildable app.
        if kind == "app" and not (has_android or has_ios):
            kind = "dart_package"

        version_raw = str(pubspec.get("version") or "")
        version_name, _, build_number = version_raw.partition("+")

        platforms = [p for p, ok in (("android", has_android), ("ios", has_ios)) if ok]
        env = pubspec.get("environment") or {}

        record = {
            "project_root": "/".join(rel_parts) or ".",
            "kind": kind,
            "app_name": pubspec.get("name"),
            "description": (pubspec.get("description") or "")[:120] or None,
            "version_name": version_name or None,
            "build_number": build_number or None,
            "dart_sdk_constraint": (env.get("sdk") if isinstance(env, dict) else None),
            "flutter_sdk_constraint": (env.get("flutter") if isinstance(env, dict) else None),
            "enabled_platforms": platforms,
            "android_application_id": _android_application_id(app_dir) if has_android else None,
            "ios_bundle_id": _ios_bundle_id(app_dir) if has_ios else None,
            "ios_extension_bundle_ids": _ios_extension_targets(app_dir) if has_ios else [],
            "build_flavors": _flavors(app_dir) if has_android else [],
            "has_existing_signing_config": bool(
                (app_dir / "android/key.properties").is_file()
                or (app_dir / "android/app/upload-keystore.jks").is_file()
            ),
            "has_firebase_config": (app_dir / "firebase.json").is_file(),
            "has_tests": (app_dir / "test").is_dir(),
            "errors": [],
        }

        if kind == "app":
            if not record["app_name"]:
                record["errors"].append("pubspec has no name")
            if has_android and not record["android_application_id"]:
                record["errors"].append(
                    "android/ present but no applicationId found in Gradle or manifest")
            if has_ios and not record["ios_bundle_id"]:
                record["errors"].append(
                    "ios/ present but no PRODUCT_BUNDLE_IDENTIFIER found")
            if not record["version_name"]:
                record["errors"].append("pubspec has no version")

        found.append(record)

    found.sort(key=lambda r: (r["project_root"].count("/"), r["project_root"]))
    return found


def to_registry_entry(record: dict, repository: str) -> dict:
    """Shape one detection into an apps/registry.yml entry.

    Emitted as DRAFT on purpose: the registry's own validator exempts DRAFT
    from required-field checks, so a partially detected app can be recorded
    without making the whole registry invalid. Promotion past DRAFT is what
    forces the gaps to be closed.
    """
    entry = {
        "lifecycle_state": "DRAFT" if record.get("errors") else "CONFIGURED",
        "repository": repository,
        "app_name": record.get("app_name"),
        "working_directory": record.get("project_root") or ".",
        "enabled_platforms": record.get("enabled_platforms") or [],
        "enabled_stores": [],
    }
    if record.get("android_application_id"):
        entry["android_application_id"] = record["android_application_id"]
    if record.get("ios_bundle_id"):
        entry["ios_bundle_id"] = record["ios_bundle_id"]
    if record.get("errors"):
        entry["blockers"] = list(record["errors"])
    return entry


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("root", type=pathlib.Path)
    ap.add_argument("--format", default="table", choices=("table", "json", "yaml"))
    ap.add_argument("--apps-only", action="store_true",
                    help="omit packages and plugins")
    ap.add_argument("--require-app", action="store_true",
                    help="exit 1 if no buildable app was found")
    ap.add_argument("--repository", default="",
                    help="owner/repo, to emit registry entries")
    args = ap.parse_args(argv)

    if not args.root.is_dir():
        print(f"::error::not a directory: {args.root}", file=sys.stderr)
        return 2

    records = detect(args.root)
    if args.apps_only:
        records = [r for r in records if r["kind"] == "app"]

    apps = [r for r in records if r["kind"] == "app"]

    if args.repository:
        payload = {r["app_name"] or r["project_root"]: to_registry_entry(r, args.repository)
                   for r in apps}
        print(yaml.safe_dump({"apps": payload}, sort_keys=True).rstrip())
    elif args.format == "json":
        print(json.dumps(records, indent=2, sort_keys=True))
    elif args.format == "yaml":
        print(yaml.safe_dump(records, sort_keys=True).rstrip())
    else:
        if not records:
            print("No pubspec.yaml found.")
        for r in records:
            flag = "OK " if not r.get("errors") else "ERR"
            print(f"[{flag}] {r['kind']:15s} {r['project_root']:28s} "
                  f"{r.get('app_name') or '-':22s} "
                  f"android={r.get('android_application_id') or '-'} "
                  f"ios={r.get('ios_bundle_id') or '-'}")
            for e in r.get("errors") or []:
                print(f"        ! {e}")
        print(f"\n{len(apps)} buildable app(s), {len(records)} project(s) total.")

    if args.require_app and not apps:
        print("::error::no buildable Flutter application detected", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
