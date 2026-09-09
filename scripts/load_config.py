#!/usr/bin/env python3
"""
Loads a consumer app's .github/cicd.yml, merges it with explicit
workflow_call input overrides (overrides win when non-empty), applies
defaults, validates the result, and writes GITHUB_OUTPUT lines.

Only the Python standard library + PyYAML is used. The composite action
installs the exact version declared in requirements/validation.txt before
calling this script.
"""
from __future__ import annotations

import os
import sys
import json
import xml.etree.ElementTree as ET

import yaml

DEFAULTS = {
    "app_name": "",
    "working_directory": ".",
    "flutter_version": "3.44.6",
    "android_application_id": "",
    "ios_bundle_id": "",
    "flavor": "",
    "build_mode": "release",
    "enabled_platforms": [],
    "enabled_stores": [],
    "release_track": "internal",
    "version_strategy": "pubspec",
    "build_apk": False,
    "artifact_retention_days": 14,
    "deployment_mode": "ci-only",
    "production_environment": "production",
    "flutter_analyze_fatal_warnings": False,
    "flutter_analyze_fatal_infos": False,
    "ios_codesign": False,
    "ios_export_method": "app-store",
    "google_play_rollout_fraction": "",
    "samsung_app_id": "",
    "huawei_app_id": "",
    "amazon_app_id": "",
    "run_integration_tests": False,
    "testing_enabled": True,
    "firebase_enabled": False,
    "firebase_project_id": "",
    "firebase_deploy_targets": "firestore:rules,firestore:indexes,storage",
}

VALID_PLATFORMS = {"android", "ios"}
VALID_STORES = {
    "google_play",
    "app_store",
    "samsung",
    "huawei",
    "amazon",
}
VALID_DEPLOYMENT_MODES = {"ci-only", "build-only", "deploy-only", "full"}
# Accepted spellings mapped onto the canonical values above. Both spellings
# are equally supported — this exists so a config file/override can use
# whichever reads clearer, not because one is more "correct" than the other.
DEPLOYMENT_MODE_ALIASES = {
    "ci_only": "ci-only",
    "build_only": "build-only",
    "build_and_artifact": "build-only",
    "deploy_only": "deploy-only",
    "build_and_deploy": "full",
}
PRODUCTION_TRACK_NAMES = {"production", "app-store", "appstore"}


def firebase_mapping_errors(merged: dict) -> list[str]:
    """Validate the canonical deploy mapping from checked-in project files.

    Mobile SDK files alone never enable Firebase deployment. When deployment is
    explicitly enabled, firebase.json plus .firebaserc projects.default are
    mandatory and every present mobile config must map to the same project.
    """
    if not merged["firebase_enabled"]:
        return []

    root = os.path.abspath(str(merged["working_directory"]))
    firebase_json = os.path.join(root, "firebase.json")
    firebase_rc = os.path.join(root, ".firebaserc")
    errors: list[str] = []
    if not os.path.isfile(firebase_json) or not os.path.isfile(firebase_rc):
        return [
            "firebase_enabled is true but firebase.json and .firebaserc are not both present "
            f"under working_directory={merged['working_directory']!r}"
        ]

    try:
        with open(firebase_json, "r", encoding="utf-8") as handle:
            firebase_doc = json.load(handle)
        if not isinstance(firebase_doc, dict):
            errors.append("firebase.json must contain a JSON object")
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"firebase.json is invalid: {exc}")

    try:
        with open(firebase_rc, "r", encoding="utf-8") as handle:
            rc_doc = json.load(handle)
        mapped_project = str((rc_doc.get("projects") or {}).get("default") or "").strip()
    except (OSError, json.JSONDecodeError, AttributeError) as exc:
        errors.append(f".firebaserc is invalid: {exc}")
        mapped_project = ""

    configured_project = str(merged["firebase_project_id"]).strip()
    if not mapped_project:
        errors.append(".firebaserc must define a non-empty projects.default")
    elif mapped_project != configured_project:
        errors.append(
            f"firebase_project_id {configured_project!r} does not match .firebaserc "
            f"projects.default {mapped_project!r}"
        )

    android_config = os.path.join(root, "android", "app", "google-services.json")
    if os.path.isfile(android_config):
        try:
            with open(android_config, "r", encoding="utf-8") as handle:
                android_doc = json.load(handle)
            android_project = str(
                (android_doc.get("project_info") or {}).get("project_id") or ""
            ).strip()
            if not android_project:
                errors.append("google-services.json has no project_info.project_id")
            elif mapped_project and android_project != mapped_project:
                errors.append(
                    f"google-services.json project {android_project!r} does not match "
                    f".firebaserc projects.default {mapped_project!r}"
                )
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            errors.append(f"google-services.json is invalid: {exc}")

    ios_config = os.path.join(root, "ios", "Runner", "GoogleService-Info.plist")
    if os.path.isfile(ios_config):
        try:
            plist = ET.parse(ios_config).getroot()
            children = list(plist.find("dict") or [])
            ios_project = ""
            for index, node in enumerate(children[:-1]):
                if node.tag == "key" and node.text == "PROJECT_ID":
                    ios_project = str(children[index + 1].text or "").strip()
                    break
            if not ios_project:
                errors.append("GoogleService-Info.plist has no PROJECT_ID")
            elif mapped_project and ios_project != mapped_project:
                errors.append(
                    f"GoogleService-Info.plist project {ios_project!r} does not match "
                    f".firebaserc projects.default {mapped_project!r}"
                )
        except (OSError, ET.ParseError) as exc:
            errors.append(f"GoogleService-Info.plist is invalid: {exc}")

    return errors


def load_yaml_config(path: str) -> dict:
    if not path or not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"::error::{path} must contain a YAML mapping at the top level")
    return data


def as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    raise SystemExit(f"::error::expected a list or comma-separated string, got {value!r}")


def override(merged: dict, key: str, raw_env_value: str, is_list: bool = False, is_bool: bool = False):
    """Apply a workflow_call input override onto `merged[key]` if the caller
    actually supplied a non-empty value; an empty override input means
    "use whatever the config file / default says", not "set to empty"."""
    if raw_env_value is None or raw_env_value == "":
        return
    if is_list:
        merged[key] = as_list(raw_env_value)
    elif is_bool:
        merged[key] = raw_env_value.strip().lower() in ("1", "true", "yes", "on")
    else:
        merged[key] = raw_env_value


def main() -> int:
    config_path = os.environ.get("CICD_CONFIG_PATH", ".github/cicd.yml")
    github_output = os.environ["GITHUB_OUTPUT"]

    file_config = load_yaml_config(config_path)

    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in file_config.items() if k in DEFAULTS})
    merged["enabled_platforms"] = as_list(file_config.get("enabled_platforms"))
    merged["enabled_stores"] = as_list(file_config.get("enabled_stores"))

    # Explicit workflow inputs override the config file when non-empty.
    override(merged, "app_name", os.environ.get("IN_APP_NAME", ""))
    override(merged, "working_directory", os.environ.get("IN_WORKING_DIRECTORY", ""))
    override(merged, "flutter_version", os.environ.get("IN_FLUTTER_VERSION", ""))
    override(merged, "android_application_id", os.environ.get("IN_ANDROID_APPLICATION_ID", ""))
    override(merged, "ios_bundle_id", os.environ.get("IN_IOS_BUNDLE_ID", ""))
    override(merged, "flavor", os.environ.get("IN_FLAVOR", ""))
    override(merged, "build_mode", os.environ.get("IN_BUILD_MODE", ""))
    override(merged, "enabled_platforms", os.environ.get("IN_ENABLED_PLATFORMS", ""), is_list=True)
    override(merged, "enabled_stores", os.environ.get("IN_ENABLED_STORES", ""), is_list=True)
    override(merged, "release_track", os.environ.get("IN_RELEASE_TRACK", ""))
    override(merged, "version_strategy", os.environ.get("IN_VERSION_STRATEGY", ""))
    override(merged, "build_apk", os.environ.get("IN_BUILD_APK", ""), is_bool=True)
    override(merged, "deployment_mode", os.environ.get("IN_DEPLOYMENT_MODE", ""))
    override(merged, "artifact_retention_days", os.environ.get("IN_ARTIFACT_RETENTION_DAYS", ""))
    override(merged, "testing_enabled", os.environ.get("IN_TESTING_ENABLED", ""), is_bool=True)
    override(merged, "firebase_enabled", os.environ.get("IN_FIREBASE_ENABLED", ""), is_bool=True)
    override(merged, "firebase_project_id", os.environ.get("IN_FIREBASE_PROJECT_ID", ""))
    override(merged, "firebase_deploy_targets", os.environ.get("IN_FIREBASE_DEPLOY_TARGETS", ""))

    # deployment_mode accepts either hyphen or underscore/upper-case
    # spelling (BUILD_ONLY, build_only, build-only, ...) — normalize once,
    # here, so every check below only has to know about the canonical form.
    dm_key = str(merged["deployment_mode"]).strip().lower().replace("-", "_")
    merged["deployment_mode"] = DEPLOYMENT_MODE_ALIASES.get(dm_key, merged["deployment_mode"].strip().lower())

    if not merged["app_name"]:
        # Fall back to the repository name rather than failing — this is
        # the one field that has a sane implicit default.
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        merged["app_name"] = repo.split("/")[-1] if "/" in repo else (repo or "app")

    errors = []
    unknown_platforms = set(merged["enabled_platforms"]) - VALID_PLATFORMS
    if unknown_platforms:
        errors.append(
            f"enabled_platforms contains unsupported value(s): {sorted(unknown_platforms)}. "
            f"Supported: {sorted(VALID_PLATFORMS)}"
        )
    unknown_stores = set(merged["enabled_stores"]) - VALID_STORES
    if unknown_stores:
        errors.append(
            f"enabled_stores contains unsupported value(s): {sorted(unknown_stores)}. "
            f"Supported: {sorted(VALID_STORES)}"
        )
    if merged["deployment_mode"] not in VALID_DEPLOYMENT_MODES:
        errors.append(
            f"deployment_mode={merged['deployment_mode']!r} is invalid. "
            f"Must be one of {sorted(VALID_DEPLOYMENT_MODES)}"
        )
    if merged["enabled_stores"] and "android" not in merged["enabled_platforms"] and "ios" not in merged["enabled_platforms"]:
        errors.append("enabled_stores is non-empty but enabled_platforms is empty — nothing would be built to deploy")
    if "google_play" in merged["enabled_stores"] and "android" not in merged["enabled_platforms"]:
        errors.append("enabled_stores includes google_play but enabled_platforms does not include android")
    if "app_store" in merged["enabled_stores"] and "ios" not in merged["enabled_platforms"]:
        errors.append("enabled_stores includes app_store but enabled_platforms does not include ios")
    for store in ("samsung", "huawei", "amazon"):
        if store in merged["enabled_stores"] and "android" not in merged["enabled_platforms"]:
            errors.append(f"enabled_stores includes {store} but enabled_platforms does not include android")
    if "amazon" in merged["enabled_stores"] and not merged["build_apk"]:
        errors.append(
            "enabled_stores includes amazon, which requires an APK (Amazon's Submission API only accepts "
            ".apk), but build_apk is false. Set build_apk: true in cicd.yml."
        )
    for store, id_field in (("samsung", "samsung_app_id"), ("huawei", "huawei_app_id"), ("amazon", "amazon_app_id")):
        if store in merged["enabled_stores"] and not str(merged.get(id_field, "")).strip():
            errors.append(f"enabled_stores includes {store} but {id_field} is not set in cicd.yml")
    if merged["firebase_enabled"] and not str(merged["firebase_project_id"]).strip():
        errors.append("firebase_enabled is true but firebase_project_id is not set in cicd.yml")
    if "android" in merged["enabled_platforms"] and not str(merged["android_application_id"]).strip():
        errors.append("enabled_platforms includes android but android_application_id is not set")
    if "ios" in merged["enabled_platforms"] and not str(merged["ios_bundle_id"]).strip():
        errors.append("enabled_platforms includes ios but ios_bundle_id is not set")
    errors.extend(firebase_mapping_errors(merged))

    if errors:
        for e in errors:
            print(f"::error::{e}")
        return 1

    is_pr = os.environ.get("GITHUB_EVENT_NAME", "") == "pull_request"
    deploy_allowed = merged["deployment_mode"] in ("deploy-only", "full") and not is_pr
    is_production_release = merged["release_track"].strip().lower() in PRODUCTION_TRACK_NAMES
    # Always a non-empty name: GitHub's `environment:` job key does not
    # reliably accept an empty-string/null expression result, so
    # non-production deploys target a separate, unprotected environment
    # rather than "no environment" (GitHub auto-creates an environment
    # with no protection rules the first time it's referenced).
    target_environment = merged["production_environment"] if is_production_release else "non-production"

    def padded(values: list) -> str:
        # ",android,ios," so callers can safely do
        # contains(outputs.platforms_padded, ',android,') without
        # accidental substring collisions.
        return "," + ",".join(values) + "," if values else ",,"

    outputs = {
        "app_name": merged["app_name"],
        "working_directory": merged["working_directory"],
        "flutter_version": merged["flutter_version"],
        "android_application_id": merged["android_application_id"],
        "ios_bundle_id": merged["ios_bundle_id"],
        "flavor": merged["flavor"],
        "build_mode": merged["build_mode"],
        "platforms_padded": padded(merged["enabled_platforms"]),
        "stores_padded": padded(merged["enabled_stores"]),
        "release_track": merged["release_track"],
        "version_strategy": merged["version_strategy"],
        "build_apk": "true" if merged["build_apk"] else "false",
        "artifact_retention_days": str(merged["artifact_retention_days"]),
        "deployment_mode": merged["deployment_mode"],
        "deploy_allowed": "true" if deploy_allowed else "false",
        "target_environment": target_environment,
        "flutter_analyze_fatal_warnings": "true" if merged["flutter_analyze_fatal_warnings"] else "false",
        "flutter_analyze_fatal_infos": "true" if merged["flutter_analyze_fatal_infos"] else "false",
        "ios_codesign": "true" if (merged["ios_codesign"] or (deploy_allowed and "app_store" in merged["enabled_stores"])) else "false",
        "ios_export_method": merged["ios_export_method"],
        "google_play_rollout_fraction": str(merged["google_play_rollout_fraction"]),
        "samsung_app_id": merged["samsung_app_id"],
        "huawei_app_id": merged["huawei_app_id"],
        "amazon_app_id": merged["amazon_app_id"],
        "run_integration_tests": "true" if merged["run_integration_tests"] else "false",
        "testing_enabled": "true" if merged["testing_enabled"] else "false",
        "firebase_enabled": "true" if merged["firebase_enabled"] else "false",
        "firebase_project_id": merged["firebase_project_id"],
        "firebase_deploy_targets": merged["firebase_deploy_targets"],
        "resolved_config_json": json.dumps(merged),
    }

    with open(github_output, "a", encoding="utf-8") as f:
        for k, v in outputs.items():
            if "\n" in v:
                delim = "EOF_CICD_CONFIG"
                f.write(f"{k}<<{delim}\n{v}\n{delim}\n")
            else:
                f.write(f"{k}={v}\n")

    print("Resolved CI/CD configuration:")
    print(json.dumps(merged, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
