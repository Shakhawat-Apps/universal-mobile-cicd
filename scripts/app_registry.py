#!/usr/bin/env python3
"""Portfolio-level app registry: the Module B configuration engine.

This sits ABOVE the existing per-app `.github/cicd.yml` validation, which it
does not replace. `scripts/validate_config.py` answers "is this one app's
config well-formed?". This answers the questions that only exist once a
portfolio has many apps:

  * Does any app collide with another on android_application_id or
    ios_bundle_id? A collision is unrecoverable at the store -- two apps
    cannot publish under one package name -- and no per-file schema check
    can ever catch it, because each file is individually valid.
  * What is an app's EFFECTIVE config, after layering
    global defaults -> per-app values -> per-environment override?
  * Which required fields are missing? (The per-app JSON schema declares no
    `required` list, so an empty config passes it.)

Deliberately dependency-free beyond PyYAML, which the platform already pins.

Commands
--------
  validate            registry structure + required fields + collisions
  list                one line per app: identifiers and enabled targets
  resolve             print one app's effective config for an environment
  check-duplicates    collisions only, for a fast pre-build gate

Exit codes: 0 = ok, 1 = validation failure, 2 = usage error.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = ROOT / "apps" / "registry.yml"

# Fields an app must resolve to before any build is attempted. Kept narrow on
# purpose: these are the ones whose absence produces a confusing mid-build
# failure rather than a clear one.
REQUIRED_FIELDS = (
    "app_name",
    "android_application_id",
    "flutter_version",
)

# Required only when the matching platform is enabled.
PLATFORM_REQUIRED = {
    "ios": ("ios_bundle_id",),
}

# Required only when the matching store is in enabled_stores.
STORE_REQUIRED = {
    "samsung": ("samsung_app_id",),
    "huawei": ("huawei_app_id",),
    "amazon": ("amazon_app_id",),
}

VALID_ENVIRONMENTS = ("development", "staging", "production")
LIFECYCLE_STATES = (
    "DRAFT",
    "CONFIGURED",
    "BUILDING",
    "QA",
    "READY",
    "UPLOADED",
    "SUBMITTED",
    "RELEASED",
    "FAILED",
    "BLOCKED",
)


class RegistryError(Exception):
    """A registry that cannot be interpreted at all (vs. merely invalid)."""


def load_registry(path: pathlib.Path) -> dict:
    if not path.exists():
        raise RegistryError(f"registry not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RegistryError(f"registry is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise RegistryError("registry root must be a mapping")
    if not isinstance(data.get("apps"), dict):
        raise RegistryError("registry must contain an 'apps' mapping")
    return data


def resolve_app(registry: dict, app_id: str, environment: str = "production") -> dict:
    """Layer defaults -> app -> environment override into one effective config.

    Later layers win per key. Shallow by design: these configs are flat
    scalars and short lists, and a deep merge would make it ambiguous whether
    an override replaces or extends a list like enabled_stores. Replace is the
    predictable choice.
    """
    if environment not in VALID_ENVIRONMENTS:
        raise RegistryError(
            f"unknown environment {environment!r}; expected one of {', '.join(VALID_ENVIRONMENTS)}"
        )
    apps = registry["apps"]
    if app_id not in apps:
        raise RegistryError(f"no such app in registry: {app_id!r}")

    app = apps[app_id] or {}
    if not isinstance(app, dict):
        raise RegistryError(f"app {app_id!r} must be a mapping")

    effective: dict = {}
    effective.update(registry.get("defaults") or {})
    effective.update({k: v for k, v in app.items() if k != "environments"})

    env_overrides = (app.get("environments") or {}).get(environment) or {}
    if not isinstance(env_overrides, dict):
        raise RegistryError(f"{app_id}.environments.{environment} must be a mapping")
    effective.update(env_overrides)

    effective["_app_id"] = app_id
    effective["_environment"] = environment
    return effective


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        return value
    return []


def find_duplicate_identifiers(registry: dict) -> list[str]:
    """Cross-app identifier collisions. Checked per environment, because an
    override can introduce a collision that the base layer does not have."""
    problems = []
    for field in ("android_application_id", "ios_bundle_id"):
        for environment in VALID_ENVIRONMENTS:
            seen: dict[str, str] = {}
            for app_id in sorted(registry["apps"]):
                try:
                    effective = resolve_app(registry, app_id, environment)
                except RegistryError:
                    continue  # structural problems are reported by validate()
                value = effective.get(field)
                if not value:
                    continue
                if value in seen:
                    problems.append(
                        f"{field} collision in {environment}: "
                        f"{app_id!r} and {seen[value]!r} both use the same identifier"
                    )
                else:
                    seen[value] = app_id
    return problems


def validate(registry: dict) -> list[str]:
    problems: list[str] = []
    apps = registry["apps"]

    if not apps:
        problems.append("registry contains no apps")

    for app_id in sorted(apps):
        app = apps[app_id]
        if not isinstance(app, dict):
            problems.append(f"{app_id}: must be a mapping")
            continue

        state = app.get("lifecycle_state", "DRAFT")
        if state not in LIFECYCLE_STATES:
            problems.append(f"{app_id}: unknown lifecycle_state {state!r}")

        for environment in VALID_ENVIRONMENTS:
            try:
                effective = resolve_app(registry, app_id, environment)
            except RegistryError as exc:
                problems.append(f"{app_id}: {exc}")
                break

            # A DRAFT app is allowed to be incomplete -- that is what DRAFT
            # means. Everything past it must resolve its required fields.
            if state == "DRAFT":
                continue

            for field in REQUIRED_FIELDS:
                if not effective.get(field):
                    problems.append(
                        f"{app_id} [{environment}]: missing required field {field!r}"
                    )

            platforms = _as_list(effective.get("enabled_platforms"))
            for platform, fields in PLATFORM_REQUIRED.items():
                if platform in platforms:
                    for field in fields:
                        if not effective.get(field):
                            problems.append(
                                f"{app_id} [{environment}]: {field!r} is required "
                                f"when '{platform}' is in enabled_platforms"
                            )

            stores = _as_list(effective.get("enabled_stores"))
            for store, fields in STORE_REQUIRED.items():
                if store in stores:
                    for field in fields:
                        if not effective.get(field):
                            problems.append(
                                f"{app_id} [{environment}]: {field!r} is required "
                                f"when '{store}' is in enabled_stores"
                            )

            # Amazon's adapter uploads an APK; a bundle-only build has nothing
            # to send it. Caught here rather than 20 minutes into a build.
            if "amazon" in stores and not effective.get("build_apk"):
                problems.append(
                    f"{app_id} [{environment}]: 'amazon' is enabled but build_apk "
                    f"is false -- the Amazon adapter uploads an APK, so the deploy "
                    f"would have no artifact"
                )

            if effective.get("firebase_enabled") and not effective.get("firebase_project_id"):
                problems.append(
                    f"{app_id} [{environment}]: firebase_enabled is true but "
                    f"firebase_project_id is unset"
                )

    problems.extend(find_duplicate_identifiers(registry))
    return problems


def cmd_validate(args) -> int:
    registry = load_registry(args.registry)
    problems = validate(registry)
    if problems:
        print(f"Registry INVALID -- {len(problems)} problem(s):")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"Registry valid: {len(registry['apps'])} app(s), no identifier collisions.")
    return 0


def cmd_check_duplicates(args) -> int:
    registry = load_registry(args.registry)
    problems = find_duplicate_identifiers(registry)
    if problems:
        print(f"Identifier COLLISIONS -- {len(problems)}:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("No android_application_id / ios_bundle_id collisions.")
    return 0


def cmd_list(args) -> int:
    registry = load_registry(args.registry)
    for app_id in sorted(registry["apps"]):
        eff = resolve_app(registry, app_id, args.environment)
        stores = ",".join(_as_list(eff.get("enabled_stores"))) or "-"
        platforms = ",".join(_as_list(eff.get("enabled_platforms"))) or "-"
        state = (registry["apps"][app_id] or {}).get("lifecycle_state", "DRAFT")
        print(
            f"{app_id:24s} {state:12s} {eff.get('android_application_id', '-'):32s} "
            f"platforms={platforms:14s} stores={stores}"
        )
    return 0


def cmd_resolve(args) -> int:
    registry = load_registry(args.registry)
    effective = resolve_app(registry, args.app, args.environment)
    if args.format == "json":
        print(json.dumps(effective, indent=2, sort_keys=True))
    else:
        print(yaml.safe_dump(effective, sort_keys=True, default_flow_style=False).rstrip())
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--registry", type=pathlib.Path, default=DEFAULT_REGISTRY,
        help=f"registry file (default: {DEFAULT_REGISTRY.relative_to(ROOT)})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate", help="structure, required fields and collisions")
    sub.add_parser("check-duplicates", help="identifier collisions only")

    p_list = sub.add_parser("list", help="one line per app")
    p_list.add_argument("--environment", default="production", choices=VALID_ENVIRONMENTS)

    p_res = sub.add_parser("resolve", help="effective config for one app")
    p_res.add_argument("--app", required=True)
    p_res.add_argument("--environment", default="production", choices=VALID_ENVIRONMENTS)
    p_res.add_argument("--format", default="yaml", choices=("yaml", "json"))

    args = parser.parse_args(argv)
    handlers = {
        "validate": cmd_validate,
        "check-duplicates": cmd_check_duplicates,
        "list": cmd_list,
        "resolve": cmd_resolve,
    }
    try:
        return handlers[args.command](args)
    except RegistryError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
