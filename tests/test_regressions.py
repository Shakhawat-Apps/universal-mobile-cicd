from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import tempfile
import threading
import time
import unittest
from unittest import mock

import yaml


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "bootstrap-new-app.ps1"
PLATFORM_REPO = "Shakhawat-Apps/universal-mobile-cicd"


def run(command: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )


def write_fake_gh(directory: Path) -> None:
    (directory / "gh.py").write_text(
        r'''import json, os, sys
args = sys.argv[1:]
exists = os.environ.get("FAKE_REPO_EXISTS") == "1"
branch = os.environ.get("FAKE_DEFAULT_BRANCH", "main")
repo = os.environ.get("FAKE_REPO", "TestOrg/fixture")
if args == ["--version"]:
    print("gh version regression-mock")
elif args[:2] == ["auth", "status"]:
    pass
elif args[:2] == ["repo", "view"]:
    if not exists:
        print("HTTP 404", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({"full_name": repo, "private": True, "visibility": "private", "default_branch": branch}))
elif args and args[0] == "api":
    endpoint = next((a for a in args[1:] if not a.startswith("-")), "")
    if endpoint == "repos/" + repo:
        if not exists:
            print("HTTP 404", file=sys.stderr)
            raise SystemExit(1)
        owner, name = repo.split("/", 1)
        print(json.dumps({"full_name": repo, "name": name, "owner": {"login": owner}, "private": True, "visibility": "private", "default_branch": branch}))
    elif endpoint.startswith("orgs/"):
        print(json.dumps({"default_repository_branch": branch}))
    elif endpoint.endswith("/actions/permissions/access"):
        print(json.dumps({"access_level": "organization"}))
    else:
        print("{}")
elif args[:2] == ["secret", "list"]:
    for name in filter(None, os.environ.get("FAKE_SECRET_NAMES", "").split(",")):
        print(name)
elif args[:2] == ["secret", "set"]:
    sys.stdin.read()
else:
    print("unsupported fake gh invocation: " + " ".join(args), file=sys.stderr)
    raise SystemExit(2)
''',
        encoding="utf-8",
    )
    (directory / "gh.cmd").write_text('@python "%~dp0gh.py" %*\r\n', encoding="utf-8")


def make_app(path: Path) -> None:
    (path / "android" / "app").mkdir(parents=True)
    (path / "pubspec.yaml").write_text(
        "name: fixture_app\nversion: 1.0.0+1\nenvironment:\n  sdk: ^3.10.0\n",
        encoding="utf-8",
    )
    (path / "android" / "app" / "build.gradle.kts").write_text(
        'android { defaultConfig { applicationId = "com.example.fixture" } }\n',
        encoding="utf-8",
    )


class BootstrapHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.fake_bin = self.base / "fake-bin"
        self.fake_bin.mkdir()
        write_fake_gh(self.fake_bin)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def invoke(
        self,
        app: Path,
        credentials: Path,
        *,
        branch: str = "main",
        repo_exists: bool = True,
        dry_run: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "PATH": str(self.fake_bin) + os.pathsep + env["PATH"],
                "BOOTSTRAP_PATH": str(BOOTSTRAP),
                "APP_PATH": str(app),
                "CREDENTIAL_PATH": str(credentials),
                "FAKE_REPO_EXISTS": "1" if repo_exists else "0",
                "FAKE_DEFAULT_BRANCH": branch,
                "FAKE_REPO": "TestOrg/fixture",
            }
        )
        command = (
            "& $env:BOOTSTRAP_PATH -AppName 'Fixture App' -RepoName 'fixture' "
            "-Org 'TestOrg' -SourcePath $env:APP_PATH "
            "-CredentialStorePath $env:CREDENTIAL_PATH "
            "-ConnectCICD:$false -ProvisionSecrets:$false"
        )
        if dry_run:
            command += " -DryRun"
        command += "; exit $LASTEXITCODE"
        return run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", command], env=env)

    def test_create_detects_main_master_and_custom_default_branches(self) -> None:
        for branch in ("main", "master", "release/trunk"):
            with self.subTest(branch=branch):
                app = self.base / branch.replace("/", "-")
                make_app(app)
                result = self.invoke(app, self.base / "empty", branch=branch, repo_exists=False, dry_run=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f'"default_branch": "{branch}"', result.stdout)
                self.assertFalse((app / ".github").exists())

    def test_existing_repo_is_idempotent_and_does_not_print_staged_secret(self) -> None:
        app = self.base / "app"
        credentials = self.base / "credentials"
        make_app(app)
        marker = "STAGED_SECRET_" + secrets.token_hex(20)
        shared = credentials / "shared"
        shared.mkdir(parents=True)
        (shared / "huawei-client-secret.txt").write_text(marker, encoding="utf-8")

        first = self.invoke(app, credentials, branch="master")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertNotIn(marker, first.stdout + first.stderr)
        generated = [app / ".github" / "cicd.yml", app / ".github" / "workflows" / "ci-cd.yml"]
        before = [hashlib.sha256(path.read_bytes()).hexdigest() for path in generated]

        second = self.invoke(app, credentials, branch="master")
        after = [hashlib.sha256(path.read_bytes()).hexdigest() for path in generated]
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(before, after)
        self.assertIn('"files_generated": []', second.stdout)
        caller = generated[1].read_text(encoding="utf-8")
        self.assertIn('branches: ["master"]', caller)
        # Read the expected ref from the manifest rather than hardcoding it:
        # a hardcoded tag makes this test fail on every release bump, which
        # says nothing about the bootstrap behaviour under test.
        release = json.loads((ROOT / "toolchain-versions.json").read_text(encoding="utf-8"))["platform_release"]
        self.assertIn(f"{PLATFORM_REPO}/.github/workflows/mobile-pipeline.yml@{release}", caller)

    def test_wrong_origin_is_rejected_before_mutation(self) -> None:
        app = self.base / "wrong-origin"
        make_app(app)
        self.assertEqual(run(["git", "init", "-q"], cwd=app).returncode, 0)
        self.assertEqual(
            run(["git", "remote", "add", "origin", "https://github.com/OtherOrg/wrong.git"], cwd=app).returncode,
            0,
        )
        result = self.invoke(app, self.base / "empty", dry_run=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Refusing to modify or push to an unexpected repository", result.stdout + result.stderr)
        self.assertFalse((app / ".github").exists())

    def test_firebase_requires_matching_canonical_mapping(self) -> None:
        app = self.base / "firebase"
        make_app(app)
        (app / "firebase.json").write_text("{}\n", encoding="utf-8")
        (app / ".firebaserc").write_text('{"projects":{"default":"fixture-project"}}\n', encoding="utf-8")
        (app / "android" / "app" / "google-services.json").write_text(
            '{"project_info":{"project_id":"fixture-project"}}\n', encoding="utf-8"
        )
        valid = self.invoke(app, self.base / "empty", repo_exists=False, dry_run=True)
        self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)
        self.assertIn('"firebase_project_id": "fixture-project"', valid.stdout)

        (app / "android" / "app" / "google-services.json").write_text(
            '{"project_info":{"project_id":"wrong-project"}}\n', encoding="utf-8"
        )
        invalid = self.invoke(app, self.base / "empty", repo_exists=False, dry_run=True)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("maps to Firebase project", invalid.stdout + invalid.stderr)

    def test_invalid_existing_config_fails_nonzero(self) -> None:
        app = self.base / "invalid-config"
        make_app(app)
        first = self.invoke(app, self.base / "empty")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        config = app / ".github" / "cicd.yml"
        config.write_text(config.read_text(encoding="utf-8") + "unknown_setting: true\n", encoding="utf-8")
        invalid = self.invoke(app, self.base / "empty")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("Additional properties are not allowed", invalid.stdout + invalid.stderr)
        self.assertIn('"overall_status": "FAILED"', invalid.stdout)


class SigningRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def create_key(self, name: str, subject: str) -> tuple[Path, str, str, str]:
        keystore = self.base / f"{name}.jks"
        password = secrets.token_urlsafe(18)
        alias = f"{name}-key"
        result = run(
            [
                "keytool", "-genkeypair", "-noprompt", "-storetype", "JKS",
                "-keystore", str(keystore), "-storepass", password, "-keypass", password,
                "-alias", alias, "-keyalg", "RSA", "-keysize", "2048", "-validity", "2",
                "-dname", subject,
            ],
            cwd=self.base,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        listing = run(
            ["keytool", "-list", "-v", "-keystore", str(keystore), "-storepass", password, "-alias", alias],
            cwd=self.base,
        )
        match = re.search(r"SHA256:\s*((?:[0-9A-F]{2}:){31}[0-9A-F]{2})", listing.stdout + listing.stderr)
        self.assertIsNotNone(match)
        return keystore, password, alias, match.group(1)

    def sign_bundle(self, name: str, keystore: Path, password: str, alias: str) -> Path:
        payload = self.base / f"payload-{name}"
        payload.mkdir()
        (payload / "manifest.txt").write_text("regression bundle\n", encoding="utf-8")
        bundle = self.base / f"{name}.aab"
        self.assertEqual(run(["jar", "--create", "--file", str(bundle), "-C", str(payload), "."]).returncode, 0)
        signed = run(
            ["jarsigner", "-keystore", str(keystore), "-storepass", password, "-keypass", password, str(bundle), alias]
        )
        self.assertEqual(signed.returncode, 0, signed.stdout + signed.stderr)
        return bundle

    def test_release_signer_matches_and_debug_signer_is_rejected(self) -> None:
        release_key, release_password, release_alias, release_fp = self.create_key(
            "release", "CN=CI Release,O=Regression,C=US"
        )
        debug_key, debug_password, debug_alias, debug_fp = self.create_key(
            "debug", "CN=Android Debug,O=Android,C=US"
        )
        release_bundle = self.sign_bundle("release", release_key, release_password, release_alias)
        report = self.base / "verification.txt"
        verified = run(
            [sys.executable, str(ROOT / "scripts" / "verify_aab_signer.py"), str(release_bundle),
             "--expected-sha256", release_fp, "--debug-sha256", debug_fp, "--report", str(report)]
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        self.assertIn("Release signer matches expected: YES", report.read_text(encoding="utf-8"))

        debug_bundle = self.sign_bundle("debug", debug_key, debug_password, debug_alias)
        rejected = run(
            [sys.executable, str(ROOT / "scripts" / "verify_aab_signer.py"), str(debug_bundle),
             "--expected-sha256", debug_fp, "--debug-sha256", debug_fp]
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("android debug certificate", (rejected.stdout + rejected.stderr).lower())

    def test_bootstrap_cryptographically_validates_keystore_and_rejects_bad_password(self) -> None:
        harness = BootstrapHarness(methodName="test_existing_repo_is_idempotent_and_does_not_print_staged_secret")
        harness.setUp()
        try:
            app = harness.base / "signing-app"
            make_app(app)
            credentials = harness.base / "credentials"
            app_credentials = credentials / "fixtureapp"
            app_credentials.mkdir(parents=True)
            keystore, password, alias, fingerprint = self.create_key(
                "bootstrap", "CN=CI Bootstrap Release,O=Regression,C=US"
            )
            shutil.copy2(keystore, app_credentials / "android-keystore.jks")
            (app_credentials / "android-keystore-password.txt").write_text(password, encoding="utf-8")
            (app_credentials / "android-key-password.txt").write_text(password, encoding="utf-8")
            (app_credentials / "android-key-alias.txt").write_text(alias, encoding="utf-8")
            valid = harness.invoke(app, credentials)
            self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)
            transcript = valid.stdout + valid.stderr
            self.assertIn(fingerprint, transcript)
            self.assertNotIn(password, transcript)
            self.assertNotIn(alias, transcript)

            (app_credentials / "android-keystore-password.txt").write_text(
                "wrong-" + secrets.token_hex(10), encoding="utf-8"
            )
            invalid = harness.invoke(app, credentials)
            self.assertNotEqual(invalid.returncode, 0)
            self.assertIn("failed cryptographic validation", invalid.stdout + invalid.stderr)
            self.assertIn('"secrets_uploaded": []', invalid.stdout)
            self.assertIn('"android_signing": "FAILED"', invalid.stdout)
        finally:
            harness.tearDown()


class StaticPolicyRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.versions = json.loads((ROOT / "toolchain-versions.json").read_text(encoding="utf-8"))

    def test_toolchain_manifest_matches_consumers(self) -> None:
        release = self.versions["platform_release"]
        flutter = self.versions["flutter"]
        self.assertEqual(yaml.safe_load((ROOT / "templates" / "cicd.yml").read_text())["flutter_version"], flutter)
        schema = json.loads((ROOT / "schemas" / "app-cicd.schema.json").read_text())
        self.assertEqual(schema["properties"]["flutter_version"]["default"], flutter)
        self.assertEqual(import_script(ROOT / "scripts" / "load_config.py").DEFAULTS["flutter_version"], flutter)
        bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
        self.assertIn(f'[string]$CentralRef = "{release}"', bootstrap)
        self.assertIn(f'flutter_version: "{flutter}"', bootstrap)

    def test_all_action_references_are_immutable(self) -> None:
        release = self.versions["platform_release"]
        for path in list((ROOT / ".github" / "workflows").glob("*.yml")) + list((ROOT / "actions").glob("*/action.yml")):
            for line in path.read_text(encoding="utf-8").splitlines():
                match = re.match(r"\s*uses:\s*([^\s#]+)", line)
                if not match:
                    continue
                value = match.group(1)
                owner_action, ref = value.rsplit("@", 1)
                if owner_action.startswith(PLATFORM_REPO):
                    self.assertEqual(ref, release, f"floating internal ref in {path}: {value}")
                else:
                    self.assertRegex(ref, r"^[0-9a-f]{40}$", f"floating external ref in {path}: {value}")
                    self.assertEqual(self.versions["actions"].get(owner_action), ref)

    def test_platform_checkout_supplies_an_explicit_token(self) -> None:
        # The default GITHUB_TOKEN is scoped to the CALLING repository, so it
        # cannot clone this (private) platform repo at run time -- the clone
        # fails with a 404 that reads as "repository not found". Every deploy
        # workflow that pulls the platform scripts must therefore pass an
        # explicit token and must preflight the condition with a real error
        # message instead of letting the checkout 404.
        offenders = []
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            if f"repository: {PLATFORM_REPO}" not in text:
                continue
            doc = yaml.safe_load(text) or {}
            for job_name, job in (doc.get("jobs") or {}).items():
                for step in job.get("steps") or []:
                    with_block = step.get("with") or {}
                    if with_block.get("repository") != PLATFORM_REPO:
                        continue
                    token = str(with_block.get("token", "")).strip()
                    if not token:
                        offenders.append(
                            f"{path.name}:{job_name} clones {PLATFORM_REPO} with no token:"
                        )
                    elif "PLATFORM_REPO_TOKEN" not in token:
                        offenders.append(
                            f"{path.name}:{job_name} token: does not reference PLATFORM_REPO_TOKEN"
                        )
            if "Preflight - platform repo access" not in text:
                offenders.append(f"{path.name} has no platform-access preflight step")
            if "\n      PLATFORM_REPO_TOKEN:\n" not in text:
                offenders.append(f"{path.name} does not declare the PLATFORM_REPO_TOKEN secret")
        self.assertEqual(offenders, [], "; ".join(offenders))

    def test_runners_dependencies_and_firebase_cli_are_pinned(self) -> None:
        workflow_text = "\n".join(
            path.read_text(encoding="utf-8") for path in (ROOT / ".github" / "workflows").glob("*.yml")
        )
        self.assertNotIn("-latest", workflow_text)
        self.assertNotIn("@latest", workflow_text)
        self.assertNotRegex(
            workflow_text,
            r"pip install[^\n]*(?:PyYAML|jsonschema|google-api-python-client|google-auth|PyJWT|cryptography)",
        )
        firebase = (ROOT / "scripts" / "firebase_deploy.sh").read_text(encoding="utf-8")
        self.assertIn(f"firebase-tools@{self.versions['firebase_tools']}", firebase)

    def test_release_signing_verification_precedes_artifact_upload(self) -> None:
        android = (ROOT / ".github" / "workflows" / "reusable-android.yml").read_text(encoding="utf-8")
        mobile = (ROOT / ".github" / "workflows" / "mobile-pipeline.yml").read_text(encoding="utf-8")
        self.assertIn("inputs.build_mode == 'release'", android)
        self.assertIn("needs.config.outputs.build_mode == 'release'", mobile)
        verify_at = android.index("Cryptographically verify release AAB signer")
        upload_at = android.index("- name: Upload AAB")
        self.assertLess(verify_at, upload_at)
        self.assertNotIn("continue-on-error", android)
        self.assertIn("steps.verify_aab.outputs.verified", android)

    def test_security_scanner_passes(self) -> None:
        result = run([sys.executable, str(ROOT / "scripts" / "security_scan.py")])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_controlled_consumer_upgrade_accepts_only_immutable_refs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            caller = Path(directory) / "ci-cd.yml"
            caller.write_text((ROOT / "templates" / "ci-cd.yml").read_text(encoding="utf-8"), encoding="utf-8")
            rejected = run([sys.executable, str(ROOT / "scripts" / "update_consumer_ref.py"), str(caller), "v1"])
            self.assertNotEqual(rejected.returncode, 0)
            target = "0123456789abcdef0123456789abcdef01234567"
            updated = run([sys.executable, str(ROOT / "scripts" / "update_consumer_ref.py"), str(caller), target])
            self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
            self.assertIn("@" + target, caller.read_text(encoding="utf-8"))


class RuntimeConfigRegression(unittest.TestCase):
    def invoke(self, app: Path, config: dict) -> subprocess.CompletedProcess[str]:
        config_path = app / ".github" / "cicd.yml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        output = app / "github-output.txt"
        env = os.environ.copy()
        env.update({"CICD_CONFIG_PATH": str(config_path), "GITHUB_OUTPUT": str(output), "GITHUB_REPOSITORY": "TestOrg/fixture"})
        return run([sys.executable, str(ROOT / "scripts" / "load_config.py")], cwd=app, env=env)

    def test_runtime_firebase_mapping_is_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory)
            (app / "firebase.json").write_text("{}\n", encoding="utf-8")
            (app / ".firebaserc").write_text('{"projects":{"default":"canonical"}}\n', encoding="utf-8")
            config = {"firebase_enabled": True, "firebase_project_id": "canonical", "working_directory": "."}
            valid = self.invoke(app, config)
            self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)
            config["firebase_project_id"] = "wrong"
            invalid = self.invoke(app, config)
            self.assertNotEqual(invalid.returncode, 0)
            self.assertIn("does not match .firebaserc", invalid.stdout + invalid.stderr)

    def test_runtime_requires_platform_identifiers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory)
            missing = self.invoke(app, {"enabled_platforms": ["android"], "deployment_mode": "build-only"})
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("android_application_id is not set", missing.stdout + missing.stderr)


class AppRegistryRegression(unittest.TestCase):
    """Module B: portfolio registry.

    These assert the validator CATCHES things. A config validator that only
    ever reports "valid" is indistinguishable from one that does nothing, so
    every rule below is proved by constructing a registry that violates it.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = import_script(ROOT / "scripts" / "app_registry.py")

    def reg(self, apps: dict, defaults: dict | None = None) -> dict:
        return {"defaults": defaults or {}, "apps": apps}

    BASE = {
        "lifecycle_state": "CONFIGURED",
        "app_name": "a",
        "flutter_version": "3.44.6",
    }

    def test_shipped_registry_is_valid(self) -> None:
        registry = self.mod.load_registry(ROOT / "apps" / "registry.yml")
        self.assertEqual(self.mod.validate(registry), [])

    def test_duplicate_android_application_id_is_detected(self) -> None:
        reg = self.reg({
            "one": {**self.BASE, "android_application_id": "com.dup.app"},
            "two": {**self.BASE, "android_application_id": "com.dup.app"},
        })
        problems = self.mod.find_duplicate_identifiers(reg)
        self.assertTrue(problems)
        self.assertIn("android_application_id collision", problems[0])

    def test_duplicate_ios_bundle_id_is_detected(self) -> None:
        reg = self.reg({
            "one": {**self.BASE, "android_application_id": "com.a.one", "ios_bundle_id": "com.dup.ios"},
            "two": {**self.BASE, "android_application_id": "com.a.two", "ios_bundle_id": "com.dup.ios"},
        })
        problems = self.mod.find_duplicate_identifiers(reg)
        self.assertTrue(any("ios_bundle_id collision" in p for p in problems))

    def test_environment_override_can_introduce_a_collision(self) -> None:
        # The subtle case: both apps are distinct at the base layer, and only
        # the staging override makes them collide. A validator that checks the
        # base layer alone reports this registry as clean.
        reg = self.reg({
            "one": {**self.BASE, "android_application_id": "com.a.one"},
            "two": {
                **self.BASE,
                "android_application_id": "com.a.two",
                "environments": {"staging": {"android_application_id": "com.a.one"}},
            },
        })
        self.assertEqual(
            [p for p in self.mod.find_duplicate_identifiers(reg) if "production" in p], []
        )
        self.assertTrue(
            [p for p in self.mod.find_duplicate_identifiers(reg) if "staging" in p],
            "staging-only collision was not detected",
        )

    def test_draft_is_exempt_but_configured_is_not(self) -> None:
        draft = self.reg({"x": {"lifecycle_state": "DRAFT"}})
        self.assertEqual(self.mod.validate(draft), [])

        configured = self.reg({"x": {"lifecycle_state": "CONFIGURED"}})
        problems = self.mod.validate(configured)
        for field in ("app_name", "android_application_id", "flutter_version"):
            self.assertTrue(
                any(field in p for p in problems), f"{field} not reported missing"
            )

    def test_ios_platform_requires_bundle_id(self) -> None:
        reg = self.reg({
            "x": {
                **self.BASE,
                "android_application_id": "com.a.x",
                "enabled_platforms": ["android", "ios"],
            }
        })
        self.assertTrue(any("ios_bundle_id" in p for p in self.mod.validate(reg)))

    def test_store_specific_app_id_is_required(self) -> None:
        for store, field in (("samsung", "samsung_app_id"),
                             ("huawei", "huawei_app_id"),
                             ("amazon", "amazon_app_id")):
            reg = self.reg({
                "x": {
                    **self.BASE,
                    "android_application_id": "com.a.x",
                    "enabled_stores": [store],
                    "build_apk": True,
                }
            })
            self.assertTrue(
                any(field in p for p in self.mod.validate(reg)),
                f"{field} not required when {store} enabled",
            )

    def test_amazon_without_apk_build_is_rejected(self) -> None:
        # Real defect this encodes: the Amazon adapter uploads an APK, so
        # enabling the store on a bundle-only build yields a deploy with no
        # artifact -- 20 minutes into a build rather than at config time.
        reg = self.reg({
            "x": {
                **self.BASE,
                "android_application_id": "com.a.x",
                "enabled_stores": ["amazon"],
                "amazon_app_id": "AMZN1",
                "build_apk": False,
            }
        })
        self.assertTrue(any("build_apk" in p for p in self.mod.validate(reg)))

    def test_firebase_enabled_requires_project_id(self) -> None:
        reg = self.reg({
            "x": {**self.BASE, "android_application_id": "com.a.x", "firebase_enabled": True}
        })
        self.assertTrue(any("firebase_project_id" in p for p in self.mod.validate(reg)))

    def test_layering_precedence_is_env_over_app_over_defaults(self) -> None:
        reg = self.reg(
            {
                "x": {
                    **self.BASE,
                    "android_application_id": "com.a.x",
                    "release_track": "app-level",
                    "environments": {"staging": {"release_track": "env-level"}},
                }
            },
            defaults={"release_track": "default-level", "artifact_retention_days": 7},
        )
        self.assertEqual(
            self.mod.resolve_app(reg, "x", "staging")["release_track"], "env-level"
        )
        self.assertEqual(
            self.mod.resolve_app(reg, "x", "production")["release_track"], "app-level"
        )
        # A key only the defaults layer sets still reaches the result.
        self.assertEqual(
            self.mod.resolve_app(reg, "x", "staging")["artifact_retention_days"], 7
        )

    def test_list_overrides_replace_rather_than_extend(self) -> None:
        reg = self.reg(
            {"x": {**self.BASE, "android_application_id": "com.a.x",
                   "environments": {"staging": {"enabled_stores": ["samsung"]}}}},
            defaults={"enabled_stores": ["google_play", "amazon"]},
        )
        self.assertEqual(
            self.mod.resolve_app(reg, "x", "staging")["enabled_stores"], ["samsung"]
        )

    def test_unknown_app_and_environment_are_errors(self) -> None:
        reg = self.reg({"x": {**self.BASE, "android_application_id": "com.a.x"}})
        with self.assertRaises(self.mod.RegistryError):
            self.mod.resolve_app(reg, "nope", "production")
        with self.assertRaises(self.mod.RegistryError):
            self.mod.resolve_app(reg, "x", "qa")

    def test_unknown_lifecycle_state_is_reported(self) -> None:
        reg = self.reg({"x": {**self.BASE, "android_application_id": "com.a.x",
                              "lifecycle_state": "SHIPPED"}})
        self.assertTrue(any("lifecycle_state" in p for p in self.mod.validate(reg)))

    def test_malformed_registry_raises_rather_than_passing(self) -> None:
        with self.assertRaises(self.mod.RegistryError):
            self.mod.load_registry(ROOT / "apps" / "does-not-exist.yml")


class FlutterDetectorRegression(unittest.TestCase):
    """Phase 3 detector. Fixtures are synthesised per test, so these assert
    detection behaviour rather than the shape of any one real repository."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = import_script(ROOT / "scripts" / "detect_flutter_apps.py")
        cls.reg = import_script(ROOT / "scripts" / "app_registry.py")

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="detect-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)

    def mkapp(self, rel, name, *, android=True, ios=True, appid="com.e.app",
              bundle="com.e.app", extensions=(), gradle_kts=False,
              use_namespace=False, manifest_only=False, flavors=(),
              version="1.0.0+1", plugin=False, flutter_dep=True):
        d = self.base / rel if rel != "." else self.base
        d.mkdir(parents=True, exist_ok=True)
        deps = "dependencies:\n  flutter:\n    sdk: flutter\n" if flutter_dep else "dependencies:\n  meta: ^1.0.0\n"
        pub = f"name: {name}\nversion: {version}\nenvironment:\n  sdk: '>=3.0.0 <4.0.0'\n{deps}"
        if plugin:
            pub += "flutter:\n  plugin:\n    platforms:\n      android:\n        package: com.e.p\n"
        (d / "pubspec.yaml").write_text(pub, encoding="utf-8")
        if android:
            app = d / "android" / "app"; app.mkdir(parents=True, exist_ok=True)
            body = ""
            if not manifest_only:
                key = "namespace" if use_namespace else "applicationId"
                body = f'android {{\n    {key} = "{appid}"\n'
                if flavors:
                    inner = "".join(f'        {f} {{\n            dimension "d"\n        }}\n' for f in flavors)
                    body += f"    productFlavors {{\n{inner}    }}\n"
                body += "}\n"
            fname = "build.gradle.kts" if gradle_kts else "build.gradle"
            (app / fname).write_text(body, encoding="utf-8")
            if gradle_kts:
                # A stale Groovy file left behind by a kts migration, carrying
                # a WRONG id. Reading it instead of the kts file is the bug.
                (app / "build.gradle").write_text('android {\n    applicationId "com.stale.OLD"\n}\n', encoding="utf-8")
            if manifest_only:
                m = app / "src" / "main"; m.mkdir(parents=True, exist_ok=True)
                (m / "AndroidManifest.xml").write_text(
                    f'<manifest package="{appid}"/>', encoding="utf-8")
        if ios:
            x = d / "ios" / "Runner.xcodeproj"; x.mkdir(parents=True, exist_ok=True)
            lines = [f"\t\t\t\tPRODUCT_BUNDLE_IDENTIFIER = {bundle};"]
            lines += [f"\t\t\t\tPRODUCT_BUNDLE_IDENTIFIER = {e};" for e in extensions]
            lines.append("\t\t\t\tPRODUCT_BUNDLE_IDENTIFIER = \"$(X).app\";")
            (x / "project.pbxproj").write_text("\n".join(lines), encoding="utf-8")
        return d

    def only_app(self):
        apps = [r for r in self.mod.detect(self.base) if r["kind"] == "app"]
        self.assertEqual(len(apps), 1, apps)
        return apps[0]

    def test_single_root_app_is_detected(self) -> None:
        self.mkapp(".", "solo")
        a = self.only_app()
        self.assertEqual((a["project_root"], a["app_name"]), (".", "solo"))
        self.assertEqual(a["enabled_platforms"], ["android", "ios"])
        self.assertEqual(a["version_name"], "1.0.0")
        self.assertEqual(a["build_number"], "1")
        self.assertEqual(a["errors"], [])

    def test_monorepo_reports_each_app_and_excludes_package_and_plugin(self) -> None:
        self.mkapp("apps/alpha", "alpha", appid="com.e.alpha", bundle="com.e.alpha")
        self.mkapp("apps/beta", "beta", appid="com.e.beta", bundle="com.e.beta")
        self.mkapp("packages/util", "util", android=False, ios=False)
        self.mkapp("packages/native", "native", plugin=True, ios=False, appid="com.e.pl")
        recs = self.mod.detect(self.base)
        kinds = {r["app_name"]: r["kind"] for r in recs}
        self.assertEqual(kinds.get("alpha"), "app")
        self.assertEqual(kinds.get("beta"), "app")
        self.assertEqual(kinds.get("util"), "dart_package")
        self.assertEqual(kinds.get("native"), "flutter_plugin")

    def test_pure_dart_package_is_not_an_app_even_with_flutter_dep(self) -> None:
        # flutter dependency but no android/ or ios/ -> not buildable.
        self.mkapp(".", "libonly", android=False, ios=False)
        self.assertEqual([r for r in self.mod.detect(self.base) if r["kind"] == "app"], [])

    def test_kts_wins_over_stale_groovy_file(self) -> None:
        self.mkapp(".", "k", gradle_kts=True, appid="com.e.correct")
        self.assertEqual(self.only_app()["android_application_id"], "com.e.correct")

    def test_namespace_and_manifest_fallbacks(self) -> None:
        self.mkapp(".", "ns", use_namespace=True, appid="com.e.ns")
        self.assertEqual(self.only_app()["android_application_id"], "com.e.ns")
        shutil.rmtree(self.base); self.base.mkdir()
        self.mkapp(".", "mf", manifest_only=True, appid="com.e.mf")
        self.assertEqual(self.only_app()["android_application_id"], "com.e.mf")

    def test_extension_bundle_ids_do_not_shadow_the_app_bundle_id(self) -> None:
        self.mkapp(".", "ext", bundle="com.e.app",
                   extensions=("com.e.app.NotificationService", "com.e.app.Widget"))
        a = self.only_app()
        self.assertEqual(a["ios_bundle_id"], "com.e.app")
        self.assertEqual(a["ios_extension_bundle_ids"],
                         ["com.e.app.NotificationService", "com.e.app.Widget"])

    def test_build_flavors_are_parsed_without_picking_up_gradle_keywords(self) -> None:
        self.mkapp(".", "fl", flavors=("dev", "prod"))
        self.assertEqual(self.only_app()["build_flavors"], ["dev", "prod"])

    def test_missing_identifiers_are_reported_not_silently_defaulted(self) -> None:
        self.mkapp(".", "bad", manifest_only=False, appid="", ios=True, bundle="com.e.b")
        (self.base / "android/app/build.gradle").write_text("android {\n}\n", encoding="utf-8")
        a = self.only_app()
        self.assertIsNone(a["android_application_id"])
        self.assertTrue(any("applicationId" in e for e in a["errors"]))

    def test_unreadable_pubspec_is_reported_not_crashed(self) -> None:
        d = self.base / "broken"; d.mkdir(parents=True)
        (d / "pubspec.yaml").write_text("name: x\n  bad:\n:::\n", encoding="utf-8")
        recs = self.mod.detect(self.base)
        self.assertTrue(any(r["kind"] == "unreadable_pubspec" for r in recs))

    def test_build_and_tooling_dirs_are_skipped(self) -> None:
        self.mkapp(".", "real")
        for junk in ("build/app", ".dart_tool/x", "ios/Pods/Y"):
            self.mkapp(junk, "junk_" + junk.replace("/", "_"), android=False, ios=False)
        names = {r["app_name"] for r in self.mod.detect(self.base)}
        self.assertIn("real", names)
        self.assertFalse([n for n in names if n and n.startswith("junk_")], names)

    def test_detected_output_feeds_the_registry_validator(self) -> None:
        # Integration: a detection must produce a registry entry the existing
        # Module B validator accepts. This is what makes onboarding automatic.
        self.mkapp("apps/one", "one", appid="com.e.one", bundle="com.e.one")
        rec = [r for r in self.mod.detect(self.base) if r["kind"] == "app"][0]
        entry = self.mod.to_registry_entry(rec, "Owner/Repo")
        self.assertEqual(entry["lifecycle_state"], "CONFIGURED")
        registry = {"defaults": {"flutter_version": "3.44.6"},
                    "apps": {"one": entry}}
        self.assertEqual(self.reg.validate(registry), [])

    def test_incomplete_detection_becomes_DRAFT_so_registry_stays_valid(self) -> None:
        self.mkapp(".", "part", ios=False)
        (self.base / "android/app/build.gradle").write_text("android {\n}\n", encoding="utf-8")
        rec = [r for r in self.mod.detect(self.base) if r["kind"] == "app"][0]
        entry = self.mod.to_registry_entry(rec, "Owner/Repo")
        self.assertEqual(entry["lifecycle_state"], "DRAFT")
        self.assertTrue(entry["blockers"])
        self.assertEqual(self.reg.validate({"defaults": {}, "apps": {"part": entry}}), [])


class WebhookReceiverRegression(unittest.TestCase):
    """Phase 3 webhook receiver. Security boundaries are asserted by trying to
    cross them, not by reading the code."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = import_script(ROOT / "services" / "webhook" / "receiver.py")

    SECRET = "s3cr3t-for-tests-only"

    def sign(self, body: bytes, secret=None) -> str:
        import hashlib as h, hmac as m
        return "sha256=" + m.new((secret or self.SECRET).encode(), body, h.sha256).hexdigest()

    # --- signature verification -------------------------------------------

    def test_valid_signature_accepted(self) -> None:
        body = b'{"a":1}'
        self.assertTrue(self.mod.verify_signature(self.SECRET, body, self.sign(body)))

    def test_tampered_body_rejected(self) -> None:
        sig = self.sign(b'{"a":1}')
        self.assertFalse(self.mod.verify_signature(self.SECRET, b'{"a":2}', sig))

    def test_wrong_secret_rejected(self) -> None:
        body = b'{"a":1}'
        self.assertFalse(
            self.mod.verify_signature(self.SECRET, body, self.sign(body, "other-secret")))

    def test_missing_malformed_and_empty_secret_all_rejected(self) -> None:
        body = b'{"a":1}'
        self.assertFalse(self.mod.verify_signature(self.SECRET, body, None))
        self.assertFalse(self.mod.verify_signature(self.SECRET, body, ""))
        # sha1 prefix must not be accepted
        self.assertFalse(self.mod.verify_signature(self.SECRET, body, "sha1=deadbeef"))
        # bare hex with no algorithm prefix
        self.assertFalse(self.mod.verify_signature(self.SECRET, body, "deadbeef"))
        # An empty configured secret must never verify: refusing to verify is
        # not the same as verifying successfully.
        self.assertFalse(self.mod.verify_signature("", body, self.sign(body, "")))

    # --- delivery dedup ---------------------------------------------------

    def test_redelivery_is_suppressed(self) -> None:
        d = self.mod.DeliveryDedup()
        self.assertFalse(d.seen_before("delivery-1"))
        self.assertTrue(d.seen_before("delivery-1"))
        self.assertFalse(d.seen_before("delivery-2"))

    def test_dedup_expires_and_is_bounded(self) -> None:
        now = [1000.0]
        d = self.mod.DeliveryDedup(ttl=10, max_entries=3, clock=lambda: now[0])
        self.assertFalse(d.seen_before("a"))
        now[0] += 100           # past the ttl
        self.assertFalse(d.seen_before("a"), "expired id should be treated as new")
        for i in range(10):
            d.seen_before(f"k{i}")
        self.assertLessEqual(len(d), 3, "dedup cache must stay bounded")

    def test_empty_delivery_id_is_never_deduped(self) -> None:
        d = self.mod.DeliveryDedup()
        self.assertFalse(d.seen_before(""))
        self.assertFalse(d.seen_before(""))

    # --- idempotency ------------------------------------------------------

    def test_idempotency_key_is_stable_and_discriminating(self) -> None:
        k = self.mod.idempotency_key
        self.assertEqual(k("o/r", "abc"), k("o/r", "abc"))
        self.assertNotEqual(k("o/r", "abc"), k("o/r", "def"))
        self.assertNotEqual(k("o/r", "abc"), k("o/other", "abc"))
        self.assertNotEqual(k("o/r", "abc", "android"), k("o/r", "abc", "ios"))

    # --- push parsing -----------------------------------------------------

    def push(self, **over):
        p = {"ref": "refs/heads/main", "after": "a" * 40, "deleted": False,
             "commits": [{"id": "a" * 40}],
             "repository": {"full_name": "o/r", "id": 5, "default_branch": "main",
                            "private": True},
             "installation": {"id": 99}}
        p.update(over)
        return p

    def test_push_is_parsed(self) -> None:
        job = self.mod.parse_push(self.push())
        self.assertEqual(job["repository"], "o/r")
        self.assertEqual(job["branch"], "main")
        self.assertIsNone(job["tag"])
        self.assertEqual(job["installation_id"], 99)
        self.assertTrue(job["idempotency_key"])

    def test_deletions_and_empty_pushes_do_not_build(self) -> None:
        self.assertIsNone(self.mod.parse_push(self.push(deleted=True)))
        self.assertIsNone(self.mod.parse_push(self.push(after="0" * 40)))
        self.assertIsNone(self.mod.parse_push(self.push(commits=[])))
        self.assertIsNone(self.mod.parse_push(self.push(repository={})))

    def test_forced_push_with_no_commits_still_builds(self) -> None:
        self.assertIsNotNone(self.mod.parse_push(self.push(commits=[], forced=True)))

    def test_tag_push_is_recognised(self) -> None:
        job = self.mod.parse_push(self.push(ref="refs/tags/v1.2.3"))
        self.assertEqual(job["tag"], "v1.2.3")
        self.assertIsNone(job["branch"])

    # --- branch gating ----------------------------------------------------

    def test_only_default_branch_and_tags_build_by_default(self) -> None:
        s = self.mod.should_build
        self.assertTrue(s(self.mod.parse_push(self.push()), []))
        scratch = self.mod.parse_push(self.push(ref="refs/heads/wip/experiment"))
        self.assertFalse(s(scratch, []), "a scratch branch must not consume a runner")
        self.assertTrue(s(self.mod.parse_push(self.push(ref="refs/tags/v1")), []))

    def test_allowlist_overrides_default_branch(self) -> None:
        s = self.mod.should_build
        job = self.mod.parse_push(self.push(ref="refs/heads/release"))
        self.assertFalse(s(job, []))
        self.assertTrue(s(job, ["release"]))
        self.assertFalse(s(self.mod.parse_push(self.push()), ["release"]))

    # --- secret redaction -------------------------------------------------

    def test_token_shapes_are_redacted(self) -> None:
        r = self.mod._redact
        for probe in ("ghp_" + "A" * 36, "ghs_" + "B" * 36,
                      "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxIn0.c2lnbmF0dXJlAAAA"):
            self.assertNotIn(probe, r(f"token={probe} trailing"))
            self.assertIn("[REDACTED]", r(f"token={probe} trailing"))
        dash, kind = "-" * 5, " ".join(["RSA", "PRIVATE", "KEY"])
        pem = f"{dash}BEGIN {kind}{dash}\nKEYBODY\n{dash}END {kind}{dash}"
        self.assertNotIn("KEYBODY", r(pem))
        self.assertIn("[REDACTED]", r(pem))

    # --- configuration health --------------------------------------------

    def test_health_reports_missing_configuration(self) -> None:
        cfg = self.mod.Config(env={})
        # missing() now reports the canonical vault name.
        self.assertIn("GH_WEBHOOK_SECRET", cfg.missing())
        self.assertIn("CENTRAL_REPO", cfg.missing())
        ok = self.mod.Config(env={"WEBHOOK_SECRET": "x", "CENTRAL_REPO": "o/r",
                                  "GITHUB_APP_ID": "1",
                                  "GITHUB_APP_PRIVATE_KEY_PATH": "/k.pem"})
        self.assertEqual(ok.missing(), [])

    def test_both_webhook_secret_names_are_honoured(self) -> None:
        # The vault provisions GH_WEBHOOK_SECRET; local .env files used
        # WEBHOOK_SECRET. Reading only one makes the other invisible and
        # the receiver rejects every delivery with nothing explaining why.
        canonical = self.mod.Config(env={"GH_WEBHOOK_SECRET": "a",
                                         "CENTRAL_REPO": "o/r", "DRY_RUN": "1"})
        alias = self.mod.Config(env={"WEBHOOK_SECRET": "b",
                                     "CENTRAL_REPO": "o/r", "DRY_RUN": "1"})
        self.assertEqual(canonical.webhook_secret, "a")
        self.assertEqual(alias.webhook_secret, "b")
        self.assertEqual(canonical.missing(), [])
        self.assertEqual(alias.missing(), [])

    def test_dry_run_does_not_require_app_credentials(self) -> None:
        cfg = self.mod.Config(env={"WEBHOOK_SECRET": "x", "CENTRAL_REPO": "o/r",
                                   "DRY_RUN": "true"})
        self.assertEqual(cfg.missing(), [])
        self.assertTrue(cfg.dry_run)

    # --- dispatch ---------------------------------------------------------

    def test_dry_run_dispatch_sends_no_request(self) -> None:
        calls = []
        cfg = self.mod.Config(env={"WEBHOOK_SECRET": "x", "CENTRAL_REPO": "o/r",
                                   "DRY_RUN": "1"})
        d = self.mod.Dispatcher(cfg, auth=None,
                                opener=lambda *a, **k: calls.append(a) or None)
        res = d.dispatch(self.mod.parse_push(self.push()))
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(calls, [], "DRY_RUN must not touch the network")

    def test_dispatch_payload_carries_repo_ref_and_idempotency_key(self) -> None:
        captured = {}

        class FakeResp:
            status = 204
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def opener(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data)
            return FakeResp()

        cfg = self.mod.Config(env={"WEBHOOK_SECRET": "x", "CENTRAL_REPO": "own/central",
                                   "GITHUB_APP_ID": "1",
                                   "GITHUB_APP_PRIVATE_KEY_PATH": "/k.pem"})

        class FakeAuth:
            def installation_token(self, _iid): return "ghs_" + "T" * 36

        job = self.mod.parse_push(self.push())
        res = self.mod.Dispatcher(cfg, auth=FakeAuth(), opener=opener).dispatch(job)
        self.assertEqual(res["status"], "dispatched")
        self.assertIn("own/central", captured["url"])
        self.assertIn("build-any-repo.yml", captured["url"])
        self.assertEqual(captured["body"]["inputs"]["repository"], "o/r")
        self.assertEqual(captured["body"]["inputs"]["ref"], job["sha"])
        self.assertEqual(captured["body"]["inputs"]["idempotency_key"],
                         job["idempotency_key"])


class JobStoreRegression(unittest.TestCase):
    """Phase A orchestrator. A controllable clock drives every time-dependent
    path, so backoff, lease expiry and recovery are asserted deterministically
    rather than by sleeping."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = import_script(ROOT / "services" / "orchestrator" / "jobstore.py")

    def setUp(self) -> None:
        self.now = [1_000_000.0]
        self.store = self.mod.JobStore(":memory:", clock=lambda: self.now[0])

    def tearDown(self) -> None:
        self.store.close()

    def tick(self, seconds: float) -> None:
        self.now[0] += seconds

    def add(self, key="k1", app="alpha", platform="all", priority=100,
            max_attempts=3, sha="a" * 40, delivery=None):
        return self.store.enqueue(
            idempotency_key=key, app_id=app, repository=f"o/{app}", sha=sha,
            platform=platform, priority=priority, max_attempts=max_attempts,
            delivery_id=delivery)

    # --- schema -----------------------------------------------------------

    def test_migrations_apply_and_are_idempotent(self) -> None:
        self.assertEqual(self.store.schema_version, self.mod.SCHEMA_VERSION)
        path = Path(tempfile.mkdtemp(prefix="js-")) / "sub" / "jobs.db"
        s1 = self.mod.JobStore(path); v1 = s1.schema_version; s1.close()
        s2 = self.mod.JobStore(path)  # reopening must not re-run migrations
        self.assertEqual(s2.schema_version, v1)
        s2.close()
        shutil.rmtree(path.parent.parent, ignore_errors=True)

    # --- idempotency ------------------------------------------------------

    def test_duplicate_idempotency_key_returns_same_job(self) -> None:
        jid1, created1 = self.add(key="dup")
        jid2, created2 = self.add(key="dup")
        self.assertTrue(created1)
        self.assertFalse(created2, "second enqueue must not create a job")
        self.assertEqual(jid1, jid2)
        self.assertEqual(self.store.stats()["total"], 1)

    def test_redelivered_webhook_does_not_create_a_second_job(self) -> None:
        self.add(key="sha-1", delivery="delivery-A")
        self.assertTrue(self.store.delivery_seen("delivery-A"))
        self.add(key="sha-1", delivery="delivery-A")
        self.assertEqual(self.store.stats()["total"], 1)

    def test_enqueue_requires_idempotency_key(self) -> None:
        with self.assertRaises(self.mod.JobStoreError):
            self.store.enqueue(idempotency_key="", app_id="a",
                               repository="o/a", sha="x")

    # --- claiming ---------------------------------------------------------

    def test_claim_respects_priority_then_age(self) -> None:
        self.add(key="low", priority=200)
        self.tick(1)
        self.add(key="high", priority=10)
        self.tick(1)
        self.add(key="high2", priority=10)
        first = self.store.claim("w1")
        second = self.store.claim("w2")
        self.assertEqual(first["idempotency_key"], "high")
        self.assertEqual(second["idempotency_key"], "high2")

    def test_claim_increments_attempts_and_sets_lease(self) -> None:
        jid, _ = self.add()
        job = self.store.claim("w1", lease_seconds=60)
        self.assertEqual(job["state"], self.mod.STATE_RUNNING)
        self.assertEqual(job["attempts"], 1)
        self.assertEqual(job["lease_owner"], "w1")
        self.assertAlmostEqual(job["lease_expires_at"], self.now[0] + 60, places=3)

    def test_a_claimed_job_is_not_handed_to_a_second_worker(self) -> None:
        self.add()
        self.assertIsNotNone(self.store.claim("w1"))
        self.assertIsNone(self.store.claim("w2"), "job was leased twice")

    def test_empty_queue_returns_none(self) -> None:
        self.assertIsNone(self.store.claim("w1"))

    def test_platform_filter_keeps_ios_work_off_a_linux_worker(self) -> None:
        self.add(key="ios-job", platform="ios")
        self.assertIsNone(
            self.store.claim("linux-1", platforms=("android", "all")),
            "a Linux worker must never be handed an iOS job")
        got = self.store.claim("mac-1", platforms=("ios",))
        self.assertEqual(got["platform"], "ios")

    def test_per_app_concurrency_cap_does_not_starve_other_apps(self) -> None:
        self.add(key="a1", app="alpha"); self.add(key="a2", app="alpha")
        self.add(key="b1", app="beta")
        self.assertEqual(self.store.claim("w1", max_per_app=1)["app_id"], "alpha")
        # alpha is at capacity, so the next claim must skip to beta rather
        # than returning nothing.
        self.assertEqual(self.store.claim("w2", max_per_app=1)["app_id"], "beta")

    def test_backoff_delay_is_not_yet_claimable(self) -> None:
        jid, _ = self.add(max_attempts=5)
        self.store.claim("w1")
        res = self.store.fail(jid, "w1", category="infrastructure", base_backoff=30)
        self.assertEqual(res["retry_in"], 30)
        self.assertIsNone(self.store.claim("w2"), "retry claimed before its delay")
        self.tick(31)
        self.assertIsNotNone(self.store.claim("w2"))

    # --- heartbeat --------------------------------------------------------

    def test_only_the_lease_holder_can_heartbeat(self) -> None:
        jid, _ = self.add()
        self.store.claim("w1", lease_seconds=60)
        self.assertTrue(self.store.heartbeat(jid, "w1", 120))
        self.assertFalse(self.store.heartbeat(jid, "impostor", 120))

    # --- completion -------------------------------------------------------

    def test_succeed_requires_the_lease_holder(self) -> None:
        jid, _ = self.add()
        self.store.claim("w1")
        self.assertFalse(self.store.succeed(jid, "w2"))
        self.assertTrue(self.store.succeed(jid, "w1"))
        self.assertEqual(self.store.get(jid)["state"], self.mod.STATE_SUCCEEDED)

    def test_recoverable_failure_requeues_with_growing_backoff(self) -> None:
        jid, _ = self.add(max_attempts=4)
        delays = []
        for _ in range(3):
            self.store.claim("w1")
            r = self.store.fail(jid, "w1", category="dependency", base_backoff=10)
            if r.get("retry_in"):
                delays.append(r["retry_in"])
            self.tick(r.get("retry_in", 0) + 1)
        self.assertEqual(delays, [10, 20, 40], "backoff must grow exponentially")

    def test_unrecoverable_failure_is_never_retried(self) -> None:
        for category in ("configuration", "application", "signing",
                         "credential", "store_rejected", "unknown"):
            store = self.mod.JobStore(":memory:", clock=lambda: self.now[0])
            jid, _ = store.enqueue(idempotency_key="k", app_id="a",
                                   repository="o/a", sha="s", max_attempts=99)
            store.claim("w1")
            res = store.fail(jid, "w1", category=category)
            self.assertEqual(res["state"], self.mod.STATE_DEAD_LETTER,
                             f"{category} must not be retried")
            self.assertEqual(res["reason"], "unrecoverable")
            store.close()

    def test_recoverable_failure_dead_letters_once_attempts_exhausted(self) -> None:
        jid, _ = self.add(max_attempts=2)
        self.store.claim("w1")
        r1 = self.store.fail(jid, "w1", category="timeout", base_backoff=1)
        self.assertEqual(r1["state"], self.mod.STATE_QUEUED)
        self.tick(5)
        self.store.claim("w1")
        r2 = self.store.fail(jid, "w1", category="timeout")
        self.assertEqual(r2["state"], self.mod.STATE_DEAD_LETTER)
        self.assertEqual(r2["reason"], "attempts_exhausted")

    def test_unknown_category_fails_closed(self) -> None:
        jid, _ = self.add(max_attempts=9)
        self.store.claim("w1")
        res = self.store.fail(jid, "w1", category="not-a-real-category")
        self.assertEqual(res["state"], self.mod.STATE_DEAD_LETTER)
        self.assertEqual(self.store.get(jid)["failure_category"], "unknown")

    def test_fail_from_a_non_holder_is_rejected(self) -> None:
        jid, _ = self.add()
        self.store.claim("w1")
        self.assertFalse(self.store.fail(jid, "w2", category="timeout")["accepted"])

    # --- crashed worker recovery -----------------------------------------

    def test_expired_lease_returns_the_job_to_the_queue(self) -> None:
        jid, _ = self.add(max_attempts=3)
        self.store.claim("crashed-worker", lease_seconds=60)
        self.assertEqual(self.store.recover_expired_leases(), [],
                         "a live lease must not be recovered")
        self.tick(61)
        self.assertEqual(self.store.recover_expired_leases(), [jid])
        self.assertEqual(self.store.get(jid)["state"], self.mod.STATE_QUEUED)
        self.assertIsNotNone(self.store.claim("healthy-worker"))

    def test_crash_loop_cannot_run_forever(self) -> None:
        # Each claim increments attempts, so repeated crashes terminate.
        jid, _ = self.add(max_attempts=2)
        for _ in range(5):
            if self.store.claim("w"):
                self.tick(10_000)
                self.store.recover_expired_leases()
        self.assertEqual(self.store.get(jid)["state"], self.mod.STATE_DEAD_LETTER)
        self.assertLessEqual(self.store.get(jid)["attempts"], 2)

    # --- cancel / replay --------------------------------------------------

    def test_cancel_works_before_terminal_and_not_after(self) -> None:
        jid, _ = self.add()
        self.assertTrue(self.store.cancel(jid))
        self.assertEqual(self.store.get(jid)["state"], self.mod.STATE_CANCELLED)
        self.assertFalse(self.store.cancel(jid), "terminal state must not re-cancel")

    def test_dead_letter_replay_is_idempotent_and_keeps_attempt_history(self) -> None:
        jid, _ = self.add(max_attempts=1)
        self.store.claim("w1")
        self.store.fail(jid, "w1", category="infrastructure")
        self.assertEqual(self.store.get(jid)["state"], self.mod.STATE_DEAD_LETTER)
        self.assertTrue(self.store.replay_dead_letter(jid))
        job = self.store.get(jid)
        self.assertEqual(job["state"], self.mod.STATE_QUEUED)
        self.assertEqual(job["attempts"], 1, "attempt history must be preserved")
        # Already re-queued, so a second replay is a no-op rather than a
        # second grant of attempts.
        self.assertFalse(self.store.replay_dead_letter(jid))

    # --- reads ------------------------------------------------------------

    def test_stats_and_listing_reflect_real_state(self) -> None:
        j1, _ = self.add(key="s1", app="alpha")
        self.add(key="s2", app="beta")
        self.store.claim("w1")
        self.assertEqual(self.store.stats()["total"], 2)
        self.assertEqual(self.store.stats()[self.mod.STATE_RUNNING], 1)
        self.assertEqual(len(self.store.list_jobs(state=self.mod.STATE_QUEUED)), 1)
        self.assertEqual(len(self.store.list_jobs(app_id="alpha")), 1)
        with self.assertRaises(self.mod.JobStoreError):
            self.store.list_jobs(state="bogus")

    def test_history_records_the_lifecycle(self) -> None:
        jid, _ = self.add(max_attempts=2)
        self.store.claim("w1")
        self.store.fail(jid, "w1", category="infrastructure", base_backoff=1)
        self.tick(5)
        self.store.claim("w1")
        self.store.succeed(jid, "w1")
        kinds = [e["kind"] for e in self.store.history(jid)]
        self.assertEqual(kinds, ["enqueued", "claimed", "retry_scheduled",
                                 "claimed", "succeeded"])

    def test_backoff_is_capped_and_rejects_bad_input(self) -> None:
        b = self.mod.backoff_seconds
        self.assertEqual(b(1, 30), 30)
        self.assertEqual(b(2, 30), 60)
        self.assertLessEqual(b(50, 30), self.mod.MAX_BACKOFF_SECONDS)
        with self.assertRaises(self.mod.JobStoreError):
            b(0)

    def test_survives_process_restart(self) -> None:
        d = Path(tempfile.mkdtemp(prefix="js-")); path = d / "jobs.db"
        s1 = self.mod.JobStore(path, clock=lambda: self.now[0])
        jid, _ = s1.enqueue(idempotency_key="persist", app_id="a",
                            repository="o/a", sha="s")
        s1.claim("w1", lease_seconds=5)
        s1.close()
        s2 = self.mod.JobStore(path, clock=lambda: self.now[0])
        self.assertEqual(s2.get(jid)["state"], self.mod.STATE_RUNNING)
        self.tick(10)
        self.assertEqual(s2.recover_expired_leases(), [jid])
        s2.close()
        shutil.rmtree(d, ignore_errors=True)


class WorkerAndArtifactRegression(unittest.TestCase):
    """Phases D + E, and the end-to-end lifecycle across all four modules.

    Builds are driven by real subprocesses invoking this interpreter, so the
    worker's execute/classify/store path is exercised for real without needing
    a Flutter SDK.
    """

    @classmethod
    def setUpClass(cls) -> None:
        base = ROOT / "services" / "orchestrator"
        cls.js = import_script(base / "jobstore.py")
        cls.art = import_script(base / "artifacts.py")
        cls.wk = import_script(base / "worker.py")
        cls.detect = import_script(ROOT / "scripts" / "detect_flutter_apps.py")
        cls.reg = import_script(ROOT / "scripts" / "app_registry.py")
        cls.rx = import_script(ROOT / "services" / "webhook" / "receiver.py")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wk-"))
        self.now = [1_000_000.0]
        self.store = self.js.JobStore(":memory:", clock=lambda: self.now[0])
        self.artifacts = self.art.ArtifactStore(
            self.art.LocalArtifactBackend(self.tmp / "blobs"),
            self.tmp / "index", clock=lambda: self.now[0])

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def enqueue(self, key="j1", app="alpha", platform="all", max_attempts=3):
        return self.store.enqueue(idempotency_key=key, app_id=app,
                                  repository=f"o/{app}", sha="a" * 40,
                                  platform=platform, max_attempts=max_attempts)[0]

    def worker(self, factory, **kw):
        return self.wk.Worker(self.store, worker_id="w1",
                              capabilities=["android", "all"],
                              artifact_store=self.artifacts,
                              build_command_factory=factory,
                              workspace_root=self.tmp / "ws",
                              heartbeat_interval=0.05, **kw)

    # ---- failure classification -----------------------------------------

    def test_classification_maps_real_tool_output(self) -> None:
        c = self.wk.classify_failure
        cases = {
            "signing": "Keystore file not found for signing config",
            "credential": "403 Forbidden: PERMISSION_DENIED on androidpublisher",
            "rate_limit": "You have exceeded a secondary rate limit: 429 Too Many Requests",
            "dependency": "Because app depends on foo ^2.0.0, version solving failed",
            "infrastructure": "fatal: Connection reset by peer",
            "configuration": "No pubspec.yaml found in the target directory",
            "application": "00:12 +40 -3: Some tests failed.",
        }
        for expected, text in cases.items():
            self.assertEqual(c(text), expected, f"{text!r} -> expected {expected}")

    def test_signing_beats_generic_build_noise(self) -> None:
        # A keystore failure arrives wrapped in Gradle error text. If the
        # generic "error:" application pattern won, a signing problem would be
        # misreported as an app defect and never surfaced as a credential gap.
        text = ("FAILURE: Build failed with an exception.\n"
                "error: Execution failed for task ':app:validateSigningRelease'.\n"
                "Keystore file not found for signing config 'release'.")
        self.assertEqual(self.wk.classify_failure(text), "signing")

    def test_unmatched_output_fails_closed_as_unknown(self) -> None:
        self.assertEqual(self.wk.classify_failure("something nobody predicted"), "unknown")
        # and the store must refuse to retry it
        self.assertFalse(self.js.FAILURE_CATEGORIES["unknown"])

    def test_timeout_exit_code_is_recognised(self) -> None:
        self.assertEqual(self.wk.classify_failure("", 124), "timeout")

    # ---- capability detection -------------------------------------------

    def test_linux_never_advertises_ios(self) -> None:
        caps = self.wk.detect_capabilities(
            system="Linux", which=lambda n: "/usr/bin/" + n, env={})
        self.assertIn("android", caps)
        self.assertNotIn("ios", caps, "Linux must never claim it can build iOS")

    def test_macos_with_xcode_advertises_ios(self) -> None:
        caps = self.wk.detect_capabilities(
            system="Darwin", which=lambda n: "/usr/bin/" + n, env={})
        self.assertIn("ios", caps)

    def test_host_without_flutter_advertises_nothing(self) -> None:
        self.assertEqual(
            self.wk.detect_capabilities(system="Linux", which=lambda n: None, env={}), [])

    def test_worker_without_capabilities_refuses_to_claim(self) -> None:
        self.enqueue()
        w = self.wk.Worker(self.store, worker_id="empty", capabilities=[],
                           build_command_factory=lambda j, p: ["true"])
        self.assertIsNone(w.claim_one())
        self.assertEqual(self.store.stats()[self.js.STATE_QUEUED], 1)

    def test_ios_job_is_left_for_a_mac_worker(self) -> None:
        self.enqueue(key="ios1", platform="ios")
        linux = self.worker(lambda j, p: ["true"])
        self.assertIsNone(linux.claim_one())
        mac = self.wk.Worker(self.store, worker_id="mac1", capabilities=["ios"],
                             build_command_factory=lambda j, p: ["true"])
        self.assertIsNotNone(mac.claim_one())

    # ---- artifact store --------------------------------------------------

    def test_store_records_checksum_and_verifies(self) -> None:
        src = self.tmp / "app-release.aab"
        src.write_bytes(b"BUNDLE" * 500)
        ref = self.artifacts.store(app_id="alpha", sha="s1", job_id="j1", source=src)
        self.assertEqual(ref.size_bytes, 3000)
        self.assertTrue(ref.is_release)
        self.assertTrue(self.artifacts.verify(ref.key))

    def test_corrupted_blob_fails_verification(self) -> None:
        src = self.tmp / "x.aab"; src.write_bytes(b"ORIGINAL")
        ref = self.artifacts.store(app_id="a", sha="s", job_id="j", source=src)
        blob = self.tmp / "blobs" / ref.key
        blob.write_bytes(b"TAMPERED")
        self.assertFalse(self.artifacts.verify(ref.key),
                         "checksum must detect modified bytes")

    def test_key_traversal_is_rejected(self) -> None:
        for bad in ({"app_id": "../etc"}, {"sha": "a/b"}, {"job_id": ".."}):
            kw = {"app_id": "a", "sha": "s", "job_id": "j", "filename": "f.txt"}
            kw.update(bad)
            with self.assertRaises(self.art.ArtifactError):
                self.art.ArtifactStore.make_key(**kw)

    def test_prune_never_deletes_the_latest_release(self) -> None:
        old_log = self.tmp / "old.log"; old_log.write_text("x")
        rel1 = self.tmp / "v1.aab"; rel1.write_bytes(b"1")
        self.artifacts.store(app_id="a", sha="s1", job_id="j1", source=old_log)
        self.artifacts.store(app_id="a", sha="s1", job_id="j1", source=rel1)
        self.now[0] += 10_000
        rel2 = self.tmp / "v2.aab"; rel2.write_bytes(b"2")
        newest = self.artifacts.store(app_id="a", sha="s2", job_id="j2", source=rel2)
        removed = self.artifacts.prune(max_age_seconds=100)
        self.assertNotIn(newest.key, removed, "latest release must survive pruning")
        self.assertTrue(any(k.endswith("old.log") for k in removed))
        self.assertTrue(self.artifacts.verify(newest.key))

    def test_s3_backend_refuses_to_pretend(self) -> None:
        # A storage backend that accepts writes and keeps nothing would make
        # every "artifact stored" claim downstream a lie.
        with self.assertRaises(self.art.ArtifactError):
            self.art.S3ArtifactBackend("bucket", client=None)

    # ---- worker execution ------------------------------------------------

    def test_successful_build_succeeds_and_stores_artifacts(self) -> None:
        jid = self.enqueue()

        def factory(job, ws):
            (ws / "out").mkdir(exist_ok=True)
            return [sys.executable, "-c",
                    "import pathlib;pathlib.Path('out/app-release.aab').write_bytes(b'AAB'*10);print('BUILD OK')"]

        out = self.worker(factory).run_once()
        self.assertEqual(out["state"], "succeeded")
        self.assertEqual(self.store.get(jid)["state"], self.js.STATE_SUCCEEDED)
        keys = out["artifacts"]
        self.assertTrue(any(k.endswith("app-release.aab") for k in keys), keys)
        self.assertTrue(any(k.endswith("build.log") for k in keys), keys)

    def test_failed_build_is_classified_and_log_is_still_kept(self) -> None:
        jid = self.enqueue(max_attempts=3)
        factory = lambda j, ws: [sys.executable, "-c",
            "import sys;print('Keystore file not found for signing config');sys.exit(1)"]
        out = self.worker(factory).run_once()
        self.assertEqual(out["category"], "signing")
        # signing is unrecoverable -> straight to dead_letter, no retry
        self.assertEqual(self.store.get(jid)["state"], self.js.STATE_DEAD_LETTER)
        self.assertTrue(any(k.endswith("build.log") for k in out["artifacts"]),
                        "a failing build's log must be preserved")

    def test_transient_failure_schedules_a_retry(self) -> None:
        jid = self.enqueue(max_attempts=3)
        factory = lambda j, ws: [sys.executable, "-c",
            "import sys;print('fatal: Connection reset by peer');sys.exit(1)"]
        out = self.worker(factory).run_once()
        self.assertEqual(out["category"], "infrastructure")
        self.assertEqual(self.store.get(jid)["state"], self.js.STATE_QUEUED)
        self.assertGreater(out["retry_in"], 0)

    def test_worker_with_no_builder_never_reports_success(self) -> None:
        jid = self.enqueue()
        w = self.wk.Worker(self.store, worker_id="w1", capabilities=["all"],
                           build_command_factory=None,
                           workspace_root=self.tmp / "ws")
        out = w.process(w.claim_one())
        self.assertEqual(out["category"], "configuration")
        self.assertNotEqual(self.store.get(jid)["state"], self.js.STATE_SUCCEEDED)

    def test_missing_command_is_not_a_silent_success(self) -> None:
        jid = self.enqueue()
        out = self.worker(lambda j, ws: ["definitely-not-a-real-binary-xyz"]).run_once()
        self.assertNotEqual(out["state"], "succeeded")
        self.assertNotEqual(self.store.get(jid)["state"], self.js.STATE_SUCCEEDED)

    def test_build_timeout_is_classified_as_timeout(self) -> None:
        self.enqueue(max_attempts=3)
        w = self.worker(lambda j, ws: [sys.executable, "-c", "import time;time.sleep(30)"],
                        build_timeout=1)
        out = w.run_once()
        self.assertEqual(out["category"], "timeout")

    def test_workspace_is_cleaned_up_after_each_job(self) -> None:
        jid = self.enqueue()
        self.worker(lambda j, ws: [sys.executable, "-c", "print(1)"]).run_once()
        self.assertFalse((self.tmp / "ws" / jid).exists(),
                         "workspace must not leak between jobs")

    def test_empty_queue_returns_none(self) -> None:
        self.assertIsNone(self.worker(lambda j, ws: ["true"]).run_once())

    def test_heartbeat_actually_extends_the_lease_from_its_thread(self) -> None:
        # Asserting only that a heartbeat wrapper was CALLED is a false
        # positive: sqlite handles are thread-bound, so the call can raise
        # inside the background thread and the lease never moves. Assert the
        # stored lease_expires_at genuinely increased.
        jid = self.enqueue()
        w = self.worker(lambda j, ws: [sys.executable, "-c", "import time;time.sleep(0.5)"],
                        lease_seconds=900)
        job = w.claim_one()
        before = self.store.get(jid)["lease_expires_at"]
        self.now[0] += 120  # advance the clock so a renewal is observable
        with self.wk.Heartbeat(self.store, jid, w.worker_id,
                               interval=0.05, lease_seconds=900) as hb:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if self.store.get(jid)["lease_expires_at"] > before:
                    break
                time.sleep(0.05)
        after = self.store.get(jid)["lease_expires_at"]
        self.assertGreater(after, before,
                           "heartbeat thread failed to renew the lease")
        self.assertGreater(hb.beats, 0)

    def test_jobstore_is_usable_from_another_thread(self) -> None:
        jid = self.enqueue()
        self.store.claim("w1", lease_seconds=60)
        errors = []

        def worker_thread():
            try:
                self.assertTrue(self.store.heartbeat(jid, "w1", 300))
            except Exception as exc:
                errors.append(exc)

        th = threading.Thread(target=worker_thread)
        th.start(); th.join(timeout=5)
        self.assertEqual(errors, [], f"cross-thread store access failed: {errors}")

    # ---- end-to-end lifecycle -------------------------------------------

    def test_full_lifecycle_push_to_artifact_without_per_app_yaml(self) -> None:
        """Webhook payload -> detection -> registry -> job -> worker -> artifact.

        The fixture repo deliberately contains no .github/workflows at all.
        """
        repo = self.tmp / "sample_app"
        (repo / "lib").mkdir(parents=True)
        (repo / "pubspec.yaml").write_text(
            "name: sample_app\nversion: 2.1.0+7\n"
            "environment:\n  sdk: '>=3.0.0 <4.0.0'\n"
            "dependencies:\n  flutter:\n    sdk: flutter\n", encoding="utf-8")
        (repo / "lib" / "main.dart").write_text("void main() {}\n", encoding="utf-8")
        gradle = repo / "android" / "app"; gradle.mkdir(parents=True)
        (gradle / "build.gradle").write_text(
            'android {\n    applicationId "com.sample.app"\n}\n', encoding="utf-8")
        self.assertFalse((repo / ".github").exists(), "fixture must have no per-app YAML")

        # 1-5: detection
        apps = [r for r in self.detect.detect(repo) if r["kind"] == "app"]
        self.assertEqual(len(apps), 1)
        self.assertEqual(apps[0]["android_application_id"], "com.sample.app")
        self.assertEqual(apps[0]["version_name"], "2.1.0")
        self.assertEqual(apps[0]["build_number"], "7")

        # 6: registration, validated by the real registry validator
        entry = self.detect.to_registry_entry(apps[0], "o/sample_app")
        self.assertEqual(self.reg.validate(
            {"defaults": {"flutter_version": "3.44.6"}, "apps": {"sample_app": entry}}), [])

        # 2-3: webhook payload parsed and signed
        payload = {"ref": "refs/heads/main", "after": "c" * 40, "deleted": False,
                   "commits": [{"id": "c" * 40}],
                   "repository": {"full_name": "o/sample_app", "id": 42,
                                  "default_branch": "main", "private": True},
                   "installation": {"id": 9}}
        pushed = self.rx.parse_push(payload)
        self.assertTrue(self.rx.should_build(pushed, []))

        # 7: job created, keyed on the receiver's own idempotency key
        jid, created = self.store.enqueue(
            idempotency_key=pushed["idempotency_key"], app_id="sample_app",
            repository=pushed["repository"], sha=pushed["sha"],
            delivery_id="delivery-E2E")
        self.assertTrue(created)

        # duplicate delivery must not create a second job
        _, created_again = self.store.enqueue(
            idempotency_key=pushed["idempotency_key"], app_id="sample_app",
            repository=pushed["repository"], sha=pushed["sha"],
            delivery_id="delivery-E2E")
        self.assertFalse(created_again)
        self.assertEqual(self.store.stats()["total"], 1)

        # 8-13: worker builds, artifacts stored, metadata saved
        def factory(job, ws):
            return [sys.executable, "-c",
                    "import pathlib;pathlib.Path('app-release.aab').write_bytes(b'Z'*64);"
                    "print('Built app-release.aab')"]

        out = self.worker(factory).run_once()
        self.assertEqual(out["state"], "succeeded")

        # 14-15: dashboard reads and history
        self.assertEqual(self.store.stats()[self.js.STATE_SUCCEEDED], 1)
        kinds = [e["kind"] for e in self.store.history(jid)]
        self.assertEqual(kinds, ["enqueued", "claimed", "succeeded"])
        refs = self.artifacts.list_for_job(jid)
        self.assertTrue(any(r.is_release for r in refs))
        for ref in refs:
            self.assertTrue(self.artifacts.verify(ref.key))

    def test_one_app_failing_does_not_block_another(self) -> None:
        self.enqueue(key="bad", app="broken")
        self.enqueue(key="good", app="healthy")

        def factory(job, ws):
            if job["app_id"] == "broken":
                return [sys.executable, "-c",
                        "import sys;print('No pubspec.yaml found');sys.exit(1)"]
            return [sys.executable, "-c", "print('ok')"]

        w = self.worker(factory)
        results = {}
        for _ in range(2):
            out = w.run_once()
            if out:
                results[out["job_id"]] = out["state"]
        self.assertEqual(sorted(results.values()), ["dead_letter", "succeeded"])


class ManagementApiRegression(unittest.TestCase):
    """Phases G + H. Driven against a real ThreadingHTTPServer over loopback,
    so routing, auth, rate limiting and serialisation are all exercised."""

    @classmethod
    def setUpClass(cls) -> None:
        base = ROOT / "services" / "orchestrator"
        cls.js = import_script(base / "jobstore.py")
        cls.art = import_script(base / "artifacts.py")
        cls.api = import_script(ROOT / "services" / "api" / "server.py")

    READ = "read-token-for-tests"
    ADMIN = "admin-token-for-tests"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="api-"))
        self.now = [1_000_000.0]
        self.store = self.js.JobStore(":memory:", clock=lambda: self.now[0])
        self.artifacts = self.art.ArtifactStore(
            self.art.LocalArtifactBackend(self.tmp / "blobs"),
            self.tmp / "index", clock=lambda: self.now[0])
        self.registry = self.tmp / "registry.yml"
        self.registry.write_text(
            "defaults: {flutter_version: '3.44.6'}\n"
            "apps:\n"
            "  alpha:\n"
            "    lifecycle_state: CONFIGURED\n"
            "    repository: o/alpha\n"
            "    app_name: alpha\n"
            "    android_application_id: com.o.alpha\n"
            "    enabled_platforms: [android]\n"
            "    enabled_stores: []\n", encoding="utf-8")
        self.httpd = self.api.build_api(
            self.store, artifacts=self.artifacts,
            read_token=self.READ, admin_token=self.ADMIN,
            registry_path=self.registry, host="127.0.0.1", port=0,
            env={"ANDROID_KEYSTORE_BASE64": "x", "ANDROID_KEYSTORE_PASSWORD": "x",
                 "ANDROID_KEY_ALIAS": "x", "ANDROID_KEY_PASSWORD": "x"})
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown(); self.httpd.server_close()
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, path, token=None, method="GET"):
        import urllib.request, urllib.error
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, method=method)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if method == "POST":
            req.data = b""
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, (json.loads(raw) if raw else {})

    def enqueue(self, key="j1", app="alpha"):
        return self.store.enqueue(idempotency_key=key, app_id=app,
                                  repository=f"o/{app}", sha="a" * 40)[0]

    # ---- authentication --------------------------------------------------

    def test_health_needs_no_credential(self) -> None:
        code, body = self.call("/health")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ok")
        self.assertIn("queue", body)

    def test_unauthenticated_data_access_is_401(self) -> None:
        for path in ("/api/stats", "/api/jobs", "/api/apps", "/api/artifacts"):
            code, _ = self.call(path)
            self.assertEqual(code, 401, f"{path} served without a token")

    def test_wrong_token_is_401(self) -> None:
        self.assertEqual(self.call("/api/stats", "nope")[0], 401)

    def test_malformed_authorization_header_is_401(self) -> None:
        import urllib.request, urllib.error
        for raw in ("Basic abc", "Bearer", "Bearer    ", self.READ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/api/stats")
            req.add_header("Authorization", raw)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    self.fail(f"header {raw!r} was accepted with {r.status}")
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 401, f"header {raw!r}")

    def test_read_token_cannot_reach_mutating_routes(self) -> None:
        jid = self.enqueue()
        code, body = self.call(f"/api/jobs/{jid}/cancel", self.READ, "POST")
        self.assertEqual(code, 403)
        self.assertEqual(self.store.get(jid)["state"], self.js.STATE_QUEUED,
                         "read token mutated state")

    def test_admin_token_also_grants_read(self) -> None:
        self.assertEqual(self.call("/api/stats", self.ADMIN)[0], 200)

    def test_api_with_no_tokens_configured_fails_closed(self) -> None:
        httpd = self.api.build_api(self.store, read_token="", admin_token="",
                                   host="127.0.0.1", port=0)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True); t.start()
        try:
            import urllib.request, urllib.error
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/stats", timeout=10)
                self.fail("unconfigured API served data")
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 503)
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_empty_bearer_never_matches_an_unset_token(self) -> None:
        auth = self.api.Auth(read_token="", admin_token="")
        self.assertEqual(auth.role_for("Bearer "), self.api.ROLE_ANON)
        self.assertEqual(auth.role_for("Bearer x"), self.api.ROLE_ANON)

    # ---- rate limiting ---------------------------------------------------

    def test_rate_limit_returns_429_and_is_per_credential(self) -> None:
        httpd = self.api.build_api(self.store, read_token=self.READ,
                                   admin_token=self.ADMIN, host="127.0.0.1",
                                   port=0, rate_limit=3)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True); t.start()
        try:
            import urllib.request, urllib.error

            def hit(token):
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/stats")
                req.add_header("Authorization", f"Bearer {token}")
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    return e.code

            codes = [hit(self.READ) for _ in range(5)]
            self.assertEqual(codes[:3], [200, 200, 200])
            self.assertIn(429, codes[3:])
            # A different credential has its own bucket.
            self.assertEqual(hit(self.ADMIN), 200)
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_limiter_window_expires(self) -> None:
        clock = [0.0]
        lim = self.api.RateLimiter(limit=2, window_seconds=10, clock=lambda: clock[0])
        self.assertTrue(lim.allow("k")); self.assertTrue(lim.allow("k"))
        self.assertFalse(lim.allow("k"))
        clock[0] += 11
        self.assertTrue(lim.allow("k"), "window did not expire")

    # ---- reads -----------------------------------------------------------

    def test_jobs_listing_and_filtering(self) -> None:
        self.enqueue("a", "alpha"); self.enqueue("b", "beta")
        code, body = self.call("/api/jobs", self.READ)
        self.assertEqual(code, 200)
        self.assertEqual(body["count"], 2)
        code, body = self.call("/api/jobs?app_id=alpha", self.READ)
        self.assertEqual(body["count"], 1)
        code, body = self.call("/api/jobs?state=queued", self.READ)
        self.assertEqual(body["count"], 2)

    def test_bad_query_parameters_are_400_not_500(self) -> None:
        self.assertEqual(self.call("/api/jobs?limit=abc", self.READ)[0], 400)
        self.assertEqual(self.call("/api/jobs?state=bogus", self.READ)[0], 400)

    def test_job_detail_history_and_404(self) -> None:
        jid = self.enqueue()
        self.store.claim("w1")
        self.store.succeed(jid, "w1")
        code, body = self.call(f"/api/jobs/{jid}", self.READ)
        self.assertEqual(code, 200)
        self.assertEqual(body["job"]["state"], "succeeded")
        code, body = self.call(f"/api/jobs/{jid}/history", self.READ)
        self.assertEqual([e["kind"] for e in body["events"]],
                         ["enqueued", "claimed", "succeeded"])
        self.assertEqual(self.call("/api/jobs/does-not-exist", self.READ)[0], 404)
        self.assertEqual(self.call("/api/jobs/nope/history", self.READ)[0], 404)

    def test_apps_endpoint_joins_registry_with_live_job_state(self) -> None:
        jid = self.enqueue("a", "alpha")
        self.store.claim("w1"); self.store.succeed(jid, "w1")
        code, body = self.call("/api/apps", self.READ)
        self.assertEqual(code, 200)
        alpha = next(a for a in body["apps"] if a["app_id"] == "alpha")
        self.assertEqual(alpha["android_application_id"], "com.o.alpha")
        self.assertEqual(alpha["lifecycle_state"], "CONFIGURED")
        self.assertIsNotNone(alpha["last_successful_build"])

    def test_artifacts_endpoints(self) -> None:
        jid = self.enqueue()
        src = self.tmp / "app.aab"; src.write_bytes(b"A" * 32)
        self.artifacts.store(app_id="alpha", sha="a" * 40, job_id=jid, source=src)
        code, body = self.call(f"/api/jobs/{jid}/artifacts", self.READ)
        self.assertEqual(code, 200)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["artifacts"][0]["sha256"],
                         hashlib.sha256(b"A" * 32).hexdigest())
        self.assertEqual(self.call("/api/artifacts", self.READ)[1]["count"], 1)

    def test_credential_readiness_reports_names_only(self) -> None:
        code, body = self.call("/api/credentials", self.READ)
        self.assertEqual(code, 200)
        android = body["groups"]["android_signing"]
        self.assertTrue(android["ready"])
        self.assertEqual(sorted(android["present"]),
                         ["ANDROID_KEYSTORE_BASE64", "ANDROID_KEYSTORE_PASSWORD",
                          "ANDROID_KEY_ALIAS", "ANDROID_KEY_PASSWORD"])
        self.assertIn("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON",
                      body["groups"]["google_play"]["missing"])
        # The value "x" was set for every android var; it must appear nowhere.
        self.assertNotIn('"x"', json.dumps(body))

    # ---- mutations -------------------------------------------------------

    def test_admin_can_cancel_and_double_cancel_is_409(self) -> None:
        jid = self.enqueue()
        self.assertEqual(self.call(f"/api/jobs/{jid}/cancel", self.ADMIN, "POST")[0], 200)
        self.assertEqual(self.store.get(jid)["state"], self.js.STATE_CANCELLED)
        self.assertEqual(self.call(f"/api/jobs/{jid}/cancel", self.ADMIN, "POST")[0], 409)

    def test_replay_requires_a_dead_lettered_job(self) -> None:
        jid = self.enqueue()
        self.assertEqual(self.call(f"/api/jobs/{jid}/replay", self.ADMIN, "POST")[0], 409)
        self.store.claim("w1")
        self.store.fail(jid, "w1", category="application")
        self.assertEqual(self.store.get(jid)["state"], self.js.STATE_DEAD_LETTER)
        self.assertEqual(self.call(f"/api/jobs/{jid}/replay", self.ADMIN, "POST")[0], 200)
        self.assertEqual(self.store.get(jid)["state"], self.js.STATE_QUEUED)

    def test_maintenance_recover_is_admin_only(self) -> None:
        jid = self.enqueue()
        self.store.claim("w1", lease_seconds=10)
        self.now[0] += 60
        self.assertEqual(self.call("/api/maintenance/recover", self.READ, "POST")[0], 403)
        code, body = self.call("/api/maintenance/recover", self.ADMIN, "POST")
        self.assertEqual(code, 200)
        self.assertEqual(body["count"], 1)

    def test_unknown_route_is_404(self) -> None:
        self.assertEqual(self.call("/api/nope", self.READ)[0], 404)

    # ---- secret hygiene --------------------------------------------------

    def test_failure_detail_is_redacted_in_responses(self) -> None:
        jid = self.enqueue()
        self.store.claim("w1")
        leaked = "ghp_" + "Z" * 36
        self.store.fail(jid, "w1", category="application",
                        detail=f"build failed, token={leaked}")
        code, body = self.call(f"/api/jobs/{jid}", self.READ)
        self.assertEqual(code, 200)
        blob = json.dumps(body)
        self.assertNotIn(leaked, blob, "a token leaked through failure_detail")
        self.assertIn("[REDACTED]", blob)

    def test_response_exposes_only_allowlisted_fields(self) -> None:
        jid = self.enqueue()
        body = self.call(f"/api/jobs/{jid}", self.READ)[1]
        self.assertNotIn("payload", body["job"],
                         "payload is not allowlisted and must not be returned")
        for field in ("id", "app_id", "state", "attempts"):
            self.assertIn(field, body["job"])

    def test_fingerprint_does_not_reveal_the_token(self) -> None:
        fp = self.api.fingerprint(self.ADMIN)
        self.assertEqual(len(fp), 8)
        self.assertNotIn(fp, self.ADMIN)
        self.assertEqual(self.api.fingerprint(""), "none")

    def test_redact_covers_common_secret_shapes(self) -> None:
        r = self.api.redact
        for probe in ("ghp_" + "A" * 36, "ghs_" + "B" * 36, "password: hunter2",
                      "api_key=abcdefghijkl"):
            self.assertIn("[REDACTED]", r(f"prefix {probe} suffix"), probe)


class VaultProvisioningRegression(unittest.TestCase):
    """Phase 2. The security refusals are asserted by attempting the unsafe
    operation, and sealed-box encryption is verified by decrypting."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.vp = import_script(ROOT / "services" / "vault" / "provisioner.py")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vault-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sa_json(self, project="p1"):
        return json.dumps({"type": "service_account", "project_id": project,
                           "private_key": "x", "client_email": "a@b.iam"})

    def full_env(self):
        env = {}
        for spec in self.vp.SHARED_CREDENTIALS:
            if spec.kind == self.vp.KIND_JSON:
                env[spec.name] = self.sa_json()
            elif spec.kind == self.vp.KIND_PEM:
                env[spec.name] = "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\nAAA\n"
            else:
                env[spec.name] = "value-" + spec.name.lower()
        return env

    class FakeTransport:
        def __init__(self, existing=(), fail_on=(), raise_on_list=False):
            self.existing = list(existing)
            self.fail_on = set(fail_on)
            self.raise_on_list = raise_on_list
            self.calls = []

        def list_secret_names(self, repo):
            if self.raise_on_list:
                raise RuntimeError("cannot list")
            return list(self.existing)

        def set_secret(self, repo, name, value):
            self.calls.append((repo, name, value))
            if name in self.fail_on:
                raise RuntimeError(f"500 server error on {name}")

    # ---- sealed box ------------------------------------------------------

    def test_sealed_box_round_trips_through_real_libsodium(self) -> None:
        try:
            from nacl.public import PrivateKey, SealedBox
        except ImportError:
            self.skipTest("PyNaCl not installed")
        priv = PrivateKey.generate()
        pub_b64 = base64.b64encode(bytes(priv.public_key)).decode()
        box = self.vp.PyNaClSealedBox()
        secret = "s3cret-value-\u00e9\u00e9"
        ciphertext = box.encrypt(pub_b64, secret)
        # Decrypting proves real encryption happened, not an encoding trick.
        plain = SealedBox(priv).decrypt(base64.b64decode(ciphertext)).decode()
        self.assertEqual(plain, secret)
        self.assertNotIn(secret, ciphertext)
        self.assertNotEqual(base64.b64encode(secret.encode()).decode(), ciphertext)

    def test_gh_cli_box_refuses_to_pretend_it_encrypted(self) -> None:
        # Returning plaintext here would push an unencrypted value to GitHub
        # while looking like encryption had occurred.
        with self.assertRaises(self.vp.ProvisionError):
            self.vp.GhCliSealedBox().encrypt("a2V5", "plaintext")

    def test_rest_transport_sends_ciphertext_not_plaintext(self) -> None:
        try:
            from nacl.public import PrivateKey, SealedBox
        except ImportError:
            self.skipTest("PyNaCl not installed")
        priv = PrivateKey.generate()
        pub_b64 = base64.b64encode(bytes(priv.public_key)).decode()
        sent = {}

        class Resp:
            def __init__(self, payload): self._p = payload; self.status = 200
            def read(self): return json.dumps(self._p).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def opener(req, timeout=None):
            if req.full_url.endswith("/public-key"):
                return Resp({"key_id": "kid1", "key": pub_b64})
            sent["body"] = json.loads(req.data)
            sent["url"] = req.full_url
            return Resp({})

        t = self.vp.RestTransport(lambda repo: "ghs_" + "T" * 36,
                                  self.vp.PyNaClSealedBox(), opener=opener)
        t.set_secret("o/r", "GH_WEBHOOK_SECRET", "hunter2")
        self.assertEqual(sent["body"]["key_id"], "kid1")
        blob = json.dumps(sent)
        self.assertNotIn("hunter2", blob, "plaintext left the process")
        decrypted = SealedBox(priv).decrypt(
            base64.b64decode(sent["body"]["encrypted_value"])).decode()
        self.assertEqual(decrypted, "hunter2")

    # ---- the isolation rule ---------------------------------------------

    def test_bulk_refuses_app_scoped_credentials_before_touching_any_repo(self) -> None:
        transport = self.FakeTransport()
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), transport)
        with self.assertRaises(self.vp.SecurityViolation) as ctx:
            p.bulk_provision(["o/a", "o/b"], ["ANDROID_KEYSTORE_BASE64"])
        self.assertIn("ANDROID_KEYSTORE_BASE64", str(ctx.exception))
        self.assertEqual(transport.calls, [],
                         "a repository was contacted before the refusal")

    def test_bulk_refuses_apple_signing_identity_too(self) -> None:
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), self.FakeTransport())
        for name in ("IOS_DISTRIBUTION_CERTIFICATE_BASE64",
                     "IOS_PROVISIONING_PROFILE_BASE64",
                     "FIREBASE_SERVICE_ACCOUNT_JSON"):
            with self.assertRaises(self.vp.SecurityViolation, msg=name):
                p.bulk_provision(["o/a"], [name])

    def test_app_scoped_is_reachable_only_with_explicit_opt_in(self) -> None:
        env = {"ANDROID_KEYSTORE_PASSWORD": "pw"}
        transport = self.FakeTransport()
        p = self.vp.Provisioner(self.vp.EnvVault(env), transport)
        refused = p.provision_one("o/a", ["ANDROID_KEYSTORE_PASSWORD"])
        self.assertEqual(refused.refused, ["ANDROID_KEYSTORE_PASSWORD"])
        self.assertEqual(transport.calls, [])
        allowed = p.provision_one("o/a", ["ANDROID_KEYSTORE_PASSWORD"],
                                  allow_app_scoped=True)
        self.assertEqual(allowed.created, ["ANDROID_KEYSTORE_PASSWORD"])

    def test_every_shared_credential_is_declared_shared(self) -> None:
        for spec in self.vp.SHARED_CREDENTIALS:
            self.assertEqual(spec.scope, self.vp.SCOPE_SHARED, spec.name)
        for spec in self.vp.APP_CREDENTIALS:
            self.assertEqual(spec.scope, self.vp.SCOPE_APP, spec.name)

    def test_briefed_shared_names_are_all_present(self) -> None:
        required = {"GH_APP_ID", "GH_APP_PRIVATE_KEY", "GH_WEBHOOK_SECRET",
                    "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "APP_STORE_CONNECT_API_KEY",
                    "APP_STORE_CONNECT_ISSUER_ID", "APP_STORE_CONNECT_KEY_ID",
                    "APPLE_TEAM_ID", "HUAWEI_CLIENT_ID", "HUAWEI_SERVICE_ACCOUNT_JSON",
                    "SAMSUNG_SERVICE_ACCOUNT_ID", "SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY"}
        self.assertEqual(required - {s.name for s in self.vp.SHARED_CREDENTIALS}, set())

    # ---- idempotency and overwrite --------------------------------------

    def test_existing_secret_is_skipped_not_replaced(self) -> None:
        transport = self.FakeTransport(existing=["GH_APP_ID"])
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), transport)
        res = p.provision_one("o/a", ["GH_APP_ID", "APPLE_TEAM_ID"])
        self.assertEqual(res.skipped_existing, ["GH_APP_ID"])
        self.assertEqual(res.created, ["APPLE_TEAM_ID"])
        self.assertEqual([c[1] for c in transport.calls], ["APPLE_TEAM_ID"])

    def test_overwrite_is_explicit(self) -> None:
        transport = self.FakeTransport(existing=["GH_APP_ID"])
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), transport)
        res = p.provision_one("o/a", ["GH_APP_ID"], overwrite=True)
        self.assertEqual(res.created, ["GH_APP_ID"])

    def test_unreadable_inventory_refuses_rather_than_guessing(self) -> None:
        transport = self.FakeTransport(raise_on_list=True)
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), transport)
        res = p.provision_one("o/a", ["GH_APP_ID"])
        self.assertEqual(res.failed, ["GH_APP_ID"])
        self.assertEqual(transport.calls, [],
                         "wrote without being able to honour no-overwrite")

    def test_dry_run_writes_nothing(self) -> None:
        transport = self.FakeTransport()
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), transport, dry_run=True)
        res = p.bulk_provision(["o/a", "o/b"])
        self.assertEqual(transport.calls, [])
        self.assertTrue(all(r.created for r in res))

    # ---- validation ------------------------------------------------------

    def test_format_validation_rejects_bad_values(self) -> None:
        v = self.vp.validate_value
        spec = self.vp.ALL_CREDENTIALS["GOOGLE_PLAY_SERVICE_ACCOUNT_JSON"]
        self.assertTrue(v(spec, "not json"))
        self.assertTrue(v(spec, json.dumps({"type": "service_account"})))
        self.assertEqual(v(spec, self.sa_json()), [])
        pem = self.vp.ALL_CREDENTIALS["GH_APP_PRIVATE_KEY"]
        self.assertTrue(v(pem, "nope"))
        self.assertEqual(v(pem, "-" * 5 + "BEGIN X" + "-" * 5), [])
        b64 = self.vp.ALL_CREDENTIALS["ANDROID_KEYSTORE_BASE64"]
        self.assertTrue(v(b64, "!!!not base64!!!"))
        self.assertEqual(v(b64, base64.b64encode(b"ks").decode()), [])
        self.assertTrue(v(pem, "   "))

    def test_invalid_value_is_never_sent(self) -> None:
        env = dict(self.full_env())
        env["GOOGLE_PLAY_SERVICE_ACCOUNT_JSON"] = "{broken"
        transport = self.FakeTransport()
        p = self.vp.Provisioner(self.vp.EnvVault(env), transport)
        res = p.provision_one("o/a", ["GOOGLE_PLAY_SERVICE_ACCOUNT_JSON"])
        self.assertEqual(res.failed, ["GOOGLE_PLAY_SERVICE_ACCOUNT_JSON"])
        self.assertEqual(transport.calls, [])

    def test_unknown_credential_name_is_refused(self) -> None:
        p = self.vp.Provisioner(self.vp.EnvVault({"X": "1"}), self.FakeTransport())
        self.assertEqual(p.provision_one("o/a", ["NOT_A_CREDENTIAL"]).refused,
                         ["NOT_A_CREDENTIAL"])

    # ---- retry behaviour -------------------------------------------------

    def test_transient_failure_is_retried_then_recorded(self) -> None:
        transport = self.FakeTransport(fail_on=["APPLE_TEAM_ID"])
        slept = []
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), transport,
                                max_attempts=3, sleeper=slept.append)
        res = p.provision_one("o/a", ["APPLE_TEAM_ID"])
        self.assertEqual(res.failed, ["APPLE_TEAM_ID"])
        self.assertEqual(len([c for c in transport.calls if c[1] == "APPLE_TEAM_ID"]), 3)
        self.assertEqual(len(slept), 2)

    def test_permission_failure_is_not_retried(self) -> None:
        class Forbidden(self.FakeTransport):
            def set_secret(self, repo, name, value):
                self.calls.append((repo, name, value))
                raise RuntimeError("403 Forbidden")

        transport = Forbidden()
        slept = []
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), transport,
                                max_attempts=5, sleeper=slept.append)
        res = p.provision_one("o/a", ["APPLE_TEAM_ID"])
        self.assertEqual(res.failed, ["APPLE_TEAM_ID"])
        self.assertEqual(len(transport.calls), 1, "a 403 must not be retried")
        self.assertEqual(slept, [])

    # ---- vaults ----------------------------------------------------------

    def test_file_vault_base64_encodes_binary_credentials(self) -> None:
        (self.tmp / "ANDROID_KEYSTORE_BASE64").write_bytes(b"\x00binary\xff")
        (self.tmp / "APPLE_TEAM_ID").write_text("TEAM123", encoding="utf-8")
        fv = self.vp.FileVault(self.tmp)
        self.assertEqual(base64.b64decode(fv.get("ANDROID_KEYSTORE_BASE64")),
                         b"\x00binary\xff")
        self.assertEqual(fv.get("APPLE_TEAM_ID"), "TEAM123")
        self.assertIsNone(fv.get("GH_APP_ID"))
        self.assertIn("APPLE_TEAM_ID", fv.available())

    def test_secret_manager_vault_requires_a_client(self) -> None:
        with self.assertRaises(self.vp.ProvisionError):
            self.vp.GoogleSecretManagerVault("proj", client=None)

    def test_secret_manager_vault_reads_through_injected_client(self) -> None:
        class Payload:
            def __init__(self, d): self.data = d
        class Resp:
            def __init__(self, d): self.payload = Payload(d)
        class Client:
            def __init__(self): self.asked = []
            def access_secret_version(self, name):
                self.asked.append(name)
                if "MISSING" in name:
                    raise RuntimeError("Secret not found")
                return Resp(b"from-sm")
        c = Client()
        v = self.vp.GoogleSecretManagerVault("proj", client=c)
        self.assertEqual(v.get("APPLE_TEAM_ID"), "from-sm")
        self.assertIn("projects/proj/secrets/APPLE_TEAM_ID/versions/latest", c.asked[0])
        self.assertIsNone(v.get("MISSING"))

    def test_readiness_reports_names_only(self) -> None:
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), self.FakeTransport())
        r = p.readiness()
        self.assertTrue(r["ready_for_bulk"])
        self.assertEqual(r["shared_missing"], [])
        self.assertIn("ANDROID_KEYSTORE_BASE64", r["app_missing"])
        blob = json.dumps(r)
        self.assertNotIn("value-apple_team_id", blob, "a value leaked into readiness")

    def test_readiness_false_when_shared_incomplete(self) -> None:
        p = self.vp.Provisioner(self.vp.EnvVault({"GH_APP_ID": "1"}), self.FakeTransport())
        self.assertFalse(p.readiness()["ready_for_bulk"])

    # ---- bulk ------------------------------------------------------------

    def test_bulk_provisions_every_repository_independently(self) -> None:
        transport = self.FakeTransport(fail_on=["APPLE_TEAM_ID"])
        p = self.vp.Provisioner(self.vp.EnvVault(self.full_env()), transport,
                                max_attempts=1)
        results = p.bulk_provision([f"o/app{i}" for i in range(4)])
        self.assertEqual(len(results), 4)
        # One failing credential must not stop the other repos or credentials.
        for r in results:
            self.assertEqual(r.failed, ["APPLE_TEAM_ID"])
            self.assertIn("GH_APP_ID", r.created)
            self.assertFalse(r.ok)

    def test_gh_cli_transport_passes_value_on_stdin_not_argv(self) -> None:
        captured = {}

        class Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        def runner(args, **kw):
            captured["args"] = args
            captured["input"] = kw.get("input")
            return Proc()

        t = self.vp.GhCliTransport(runner=runner)
        t.set_secret("o/r", "GH_APP_ID", "12345")
        self.assertNotIn("12345", " ".join(captured["args"]),
                         "secret appeared in argv, visible in the process table")
        self.assertEqual(captured["input"], "12345")
        self.assertIn("--body-file", captured["args"])

    def test_real_huawei_typo_is_caught(self) -> None:
        # The exact name found configured on the central repo 2026-12-13.
        # Two typos: HUWAEI transposes A/W, SERVICES adds an S. Without this
        # check the Huawei adapter reports "no credential configured" forever.
        report = self.vp.audit_secret_names(
            ["HUWAEI_SERVICES_ACCOUNT_JSON", "HUAWEI_CLIENT_ID"])
        self.assertFalse(report["clean"])
        typo = report["probable_typos"][0]
        self.assertEqual(typo["configured"], "HUWAEI_SERVICES_ACCOUNT_JSON")
        self.assertEqual(typo["probable_intent"], "HUAWEI_SERVICE_ACCOUNT_JSON")
        self.assertGreater(typo["similarity"], 0.9)

    def test_correct_names_audit_clean(self) -> None:
        names = [s.name for s in self.vp.SHARED_CREDENTIALS]
        report = self.vp.audit_secret_names(names)
        self.assertTrue(report["clean"])
        self.assertEqual(report["probable_typos"], [])
        self.assertEqual(report["missing_expected"], [])
        self.assertEqual(sorted(report["recognised"]), sorted(names))

    def test_a_correctly_spelled_name_is_not_reported_as_its_own_typo(self) -> None:
        # If the canonical name is already configured, a similar extra name
        # must not be attributed to it.
        report = self.vp.audit_secret_names(
            ["HUAWEI_SERVICE_ACCOUNT_JSON", "HUAWEI_SERVICE_ACCOUNT_JSON_OLD"])
        intents = [t["probable_intent"] for t in report["probable_typos"]]
        self.assertNotIn("HUAWEI_SERVICE_ACCOUNT_JSON", intents)

    def test_unrelated_custom_secret_is_noted_not_flagged_as_typo(self) -> None:
        report = self.vp.audit_secret_names(["MY_UNRELATED_WEBHOOK_URL"])
        self.assertEqual(report["probable_typos"], [])
        self.assertIn("MY_UNRELATED_WEBHOOK_URL", report["unknown"])
        self.assertTrue(report["clean"], "an unknown name is not a typo")

    def test_samsung_content_id_is_recognised_not_mistaken_for_account_id(self) -> None:
        report = self.vp.audit_secret_names(["SAMSUNG_CONTENT_ID"], expect=[])
        self.assertEqual(report["probable_typos"], [])
        self.assertIn("SAMSUNG_CONTENT_ID", report["recognised"])

    def test_missing_expected_names_are_listed(self) -> None:
        report = self.vp.audit_secret_names(["GH_APP_ID"], expect=["GH_APP_ID", "APPLE_TEAM_ID"])
        self.assertEqual(report["missing_expected"], ["APPLE_TEAM_ID"])
        self.assertTrue(report["clean"], "missing is not the same as misspelled")

    def test_auditor_reads_names_only(self) -> None:
        report = self.vp.audit_secret_names(["GH_APP_ID", "HUWAEI_SERVICES_ACCOUNT_JSON"])
        blob = json.dumps(report)
        for shape in ("BEGIN", "ghp_", "private_key"):
            self.assertNotIn(shape, blob)

    def test_assert_no_secret_in_detects_private_key_material(self) -> None:
        with self.assertRaises(self.vp.SecurityViolation):
            self.vp.assert_no_secret_in("-" * 5 + "BEGIN RSA PRIVATE KEY" + "-" * 5, "x")
        self.vp.assert_no_secret_in("harmless text", "x")


NB_VENV = ROOT / ".venv-notebooks"
NB_FIXTURES = ROOT / "tests" / "fixtures" / "notebooks"


class NotebookEngineRegression(unittest.TestCase):
    """Phase 8. Discovery and validation run in the platform interpreter;
    execution tests drive a REAL Jupyter kernel in .venv-notebooks and are
    skipped (never faked) when that environment is absent."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.eng = import_script(ROOT / "services" / "notebooks" / "engine.py")
        cls.env = cls.eng.NotebookEnvironment(NB_VENV)
        cls.live = cls.env.exists and cls.env.has_module("nbclient")

    def setUp(self) -> None:
        self.out = Path(tempfile.mkdtemp(prefix="nbt-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.out, ignore_errors=True)

    def runner(self):
        if not self.live:
            self.skipTest("notebook venv absent: python -m venv .venv-notebooks && "
                          ".venv-notebooks/Scripts/python -m pip install -r requirements/notebooks.txt")
        return self.eng.NotebookRunner(self.env)

    def fx(self, name):
        return NB_FIXTURES / name

    # ---- validation (no kernel needed) -----------------------------------

    def test_valid_notebook_passes_validation(self) -> None:
        ref = self.eng.validate_notebook(self.fx("ok_simple.ipynb"))
        self.assertTrue(ref.valid, ref.errors)
        self.assertEqual(ref.code_cell_count, 2)
        self.assertEqual(ref.kernel_name, "python3")
        self.assertEqual(ref.language, "python")

    def test_malformed_json_is_diagnosed_not_raised(self) -> None:
        ref = self.eng.validate_notebook(self.fx("malformed.ipynb"))
        self.assertFalse(ref.valid)
        self.assertTrue(any("not valid JSON" in e for e in ref.errors), ref.errors)

    def test_missing_kernelspec_is_reported(self) -> None:
        ref = self.eng.validate_notebook(self.fx("no_kernel.ipynb"))
        self.assertFalse(ref.valid)
        self.assertTrue(any("kernelspec" in e for e in ref.errors), ref.errors)

    def test_missing_file_is_reported(self) -> None:
        ref = self.eng.validate_notebook(self.out / "nope.ipynb")
        self.assertFalse(ref.valid)

    def test_discovery_finds_fixtures_and_skips_checkpoints(self) -> None:
        ck = NB_FIXTURES / ".ipynb_checkpoints"
        ck.mkdir(exist_ok=True)
        (ck / "ghost.ipynb").write_text("{}", encoding="utf-8")
        try:
            found = {n.path for n in self.eng.discover_notebooks(NB_FIXTURES)}
            self.assertIn("ok_simple.ipynb", found)
            self.assertFalse([p for p in found if "checkpoint" in p], found)
        finally:
            shutil.rmtree(ck, ignore_errors=True)

    # ---- classification --------------------------------------------------

    def _repo(self, files: dict) -> Path:
        base = self.out / "repo"
        for rel, content in files.items():
            p = base / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        return base

    def _nb(self, code: str) -> str:
        return json.dumps({"cells": [{"cell_type": "code", "metadata": {},
                                      "outputs": [], "source": code,
                                      "execution_count": None}],
                           "metadata": {"kernelspec": {"name": "python3"}},
                           "nbformat": 4, "nbformat_minor": 5})

    def test_classification_separates_notebook_shapes(self) -> None:
        e = self.eng
        cases = [
            ({"a.ipynb": self._nb("print(1)")}, e.KIND_NOTEBOOK_ONLY),
            ({"a.ipynb": self._nb("import pandas as pd")}, e.KIND_DATA_SCIENCE),
            ({"a.ipynb": self._nb("import torch")}, e.KIND_ML_NOTEBOOK),
            ({"a.ipynb": self._nb("print(1)"), "requirements.txt": "requests\n"},
             e.KIND_PYTHON_NOTEBOOK),
            ({"requirements.txt": "requests\n", "main.py": "print(1)"}, e.KIND_PYTHON_ONLY),
            ({"README.md": "hi"}, e.KIND_UNKNOWN),
        ]
        for files, expected in cases:
            shutil.rmtree(self.out / "repo", ignore_errors=True)
            got = self.eng.classify_repository(self._repo(files))["kind"]
            self.assertEqual(got, expected, f"{list(files)} -> {got}")

    def test_notebook_plus_flutter_is_not_misread_as_a_flutter_app(self) -> None:
        # A mixed repo must be recognised as mixed; handing it to the Flutter
        # builder alone would silently skip every notebook.
        repo = self._repo({"analysis.ipynb": self._nb("import pandas"),
                           "pubspec.yaml": "name: app\n"})
        info = self.eng.classify_repository(repo)
        self.assertEqual(info["kind"], self.eng.KIND_MIXED_FLUTTER)
        self.assertTrue(info["has_flutter_project"])
        self.assertEqual(info["notebook_count"], 1)

    def test_gpu_is_hinted_never_assumed(self) -> None:
        repo = self._repo({"t.ipynb": self._nb("import torch")})
        self.assertTrue(self.eng.classify_repository(repo)["requires_gpu_hint"])
        shutil.rmtree(repo, ignore_errors=True)
        repo = self._repo({"t.ipynb": self._nb("import pandas")})
        self.assertFalse(self.eng.classify_repository(repo)["requires_gpu_hint"])

    # ---- secret handling --------------------------------------------------

    def test_platform_credentials_are_scrubbed_from_the_runtime_env(self) -> None:
        dirty = {"GH_APP_PRIVATE_KEY": "k", "APP_REPO_TOKEN": "t",
                 "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON": "j", "ANDROID_KEY_ALIAS": "a",
                 "GITHUB_TOKEN": "g", "API_ADMIN_TOKEN": "x",
                 "PATH": "/usr/bin", "HOME": "/home/u"}
        clean = self.eng.scrub_environment(dirty)
        for leaked in ("GH_APP_PRIVATE_KEY", "APP_REPO_TOKEN", "GITHUB_TOKEN",
                       "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "ANDROID_KEY_ALIAS",
                       "API_ADMIN_TOKEN"):
            self.assertNotIn(leaked, clean, f"{leaked} reachable from notebook code")
        self.assertEqual(clean["PATH"], "/usr/bin")
        self.assertEqual(clean["MPLBACKEND"], "Agg")

    def test_redaction_covers_secret_shapes(self) -> None:
        r = self.eng.redact
        for probe in ("ghp_" + "A" * 36, "AKIA" + "B" * 16, "password: hunter2",
                      "api_key=abcdefghijkl"):
            self.assertIn("[REDACTED]", r(f"x {probe} y"), probe)

    # ---- the never-overwrite rule ----------------------------------------

    def test_executing_a_notebook_over_itself_is_refused(self) -> None:
        if not self.live:
            self.skipTest("notebook venv absent")
        src = self.out / "same.ipynb"
        shutil.copy(self.fx("ok_simple.ipynb"), src)
        with self.assertRaises(self.eng.NotebookError):
            self.eng.NotebookRunner(self.env).execute(src, src)

    # ---- real kernel execution -------------------------------------------

    def test_valid_notebook_executes_and_records_output(self) -> None:
        r = self.runner().execute(self.fx("ok_simple.ipynb"),
                                  self.out / "ok.ipynb", cell_timeout=120)
        self.assertTrue(r.ok, r.output[-600:])
        self.assertEqual(r.failed_cells, [])
        self.assertIn("answer=42", (self.out / "ok.ipynb").read_text(encoding="utf-8"))
        self.assertGreater(r.duration_seconds, 0)

    def test_source_notebook_is_never_modified(self) -> None:
        src = self.fx("ok_simple.ipynb")
        before = src.read_bytes()
        self.runner().execute(src, self.out / "copy.ipynb", cell_timeout=120)
        self.assertEqual(src.read_bytes(), before,
                         "the human-edited source notebook was rewritten")

    def test_failed_cell_is_detected_and_never_reported_as_success(self) -> None:
        r = self.runner().execute(self.fx("failing_cell.ipynb"),
                                  self.out / "fail.ipynb", cell_timeout=120)
        self.assertFalse(r.ok)
        self.assertEqual(len(r.failed_cells), 1)
        self.assertEqual(r.failed_cells[0]["ename"], "ValueError")
        self.assertEqual(r.failed_cells[0]["cell_index"], 1)

    def test_missing_dependency_surfaces_as_module_not_found(self) -> None:
        r = self.runner().execute(self.fx("missing_dependency.ipynb"),
                                  self.out / "dep.ipynb", cell_timeout=120)
        self.assertFalse(r.ok)
        self.assertEqual(r.failed_cells[0]["ename"], "ModuleNotFoundError")

    def test_parameters_override_the_notebooks_own_defaults(self) -> None:
        # Regression: inserting the injected cell at index 0 lets the
        # notebook's own defaults run afterwards and silently overwrite it.
        # Papermill inserts AFTER the cell tagged "parameters".
        runner = self.runner()
        r = runner.execute(self.fx("parameterised.ipynb"), self.out / "p.ipynb",
                           parameters={"multiplier": 7}, cell_timeout=120)
        self.assertTrue(r.ok, r.output[-600:])
        text = (self.out / "p.ipynb").read_text(encoding="utf-8")
        self.assertIn("result=70", text)
        self.assertNotIn("result=10", text)
        d = runner.execute(self.fx("parameterised.ipynb"), self.out / "d.ipynb",
                           cell_timeout=120)
        self.assertIn("result=10", (self.out / "d.ipynb").read_text(encoding="utf-8"))

    def test_timeout_is_enforced_and_marked(self) -> None:
        r = self.runner().execute(self.fx("slow.ipynb"), self.out / "slow.ipynb",
                                  timeout=8, cell_timeout=5)
        self.assertFalse(r.ok)
        self.assertTrue(r.timed_out or r.failed_cells,
                        "a 45s sleep under an 8s budget neither timed out nor errored")

    def test_secret_printed_by_a_cell_is_redacted_from_captured_output(self) -> None:
        r = self.runner().execute(self.fx("prints_secret.ipynb"),
                                  self.out / "sec.ipynb", cell_timeout=120)
        self.assertNotIn("ghp_" + "A" * 36, r.output)

    def test_html_and_python_exports_are_produced(self) -> None:
        runner = self.runner()
        runner.execute(self.fx("ok_simple.ipynb"), self.out / "ok.ipynb", cell_timeout=120)
        html = runner.convert(self.out / "ok.ipynb", "html", self.out / "reports")
        py = runner.convert(self.out / "ok.ipynb", "python", self.out / "reports")
        self.assertIsNotNone(html, "nbconvert --to html produced nothing")
        self.assertTrue(html.read_text(encoding="utf-8", errors="replace").lstrip()
                        .lower().startswith("<!doctype html"))
        self.assertIsNotNone(py)
        self.assertIn("6 * 7", py.read_text(encoding="utf-8"))

    def test_unsupported_export_format_is_rejected(self) -> None:
        if not self.live:
            self.skipTest("notebook venv absent")
        with self.assertRaises(self.eng.NotebookError):
            self.eng.NotebookRunner(self.env).convert(
                self.fx("ok_simple.ipynb"), "powerpoint", self.out)

    def test_execution_report_counts_match_results(self) -> None:
        runner = self.runner()
        good = runner.execute(self.fx("ok_simple.ipynb"), self.out / "g.ipynb",
                              cell_timeout=120)
        bad = runner.execute(self.fx("failing_cell.ipynb"), self.out / "b.ipynb",
                             cell_timeout=120)
        rep = self.eng.execution_report([good, bad], repository="o/r", commit="abc")
        self.assertEqual((rep["total"], rep["succeeded"], rep["failed"]), (2, 1, 1))
        self.assertEqual(rep["repository"], "o/r")

    def test_artifact_checksum_is_stable_and_content_dependent(self) -> None:
        a = self.out / "a.txt"; a.write_bytes(b"payload")
        b = self.out / "b.txt"; b.write_bytes(b"payload")
        c = self.out / "c.txt"; c.write_bytes(b"different")
        self.assertEqual(self.eng.checksum(a), self.eng.checksum(b))
        self.assertNotEqual(self.eng.checksum(a), self.eng.checksum(c))

    def test_environment_reports_a_real_kernel(self) -> None:
        if not self.live:
            self.skipTest("notebook venv absent")
        self.assertIn("python3", self.env.kernel_specs())


class IosSigningRegression(unittest.TestCase):
    """Phase 6B. Certificates and profiles are generated for real with
    openssl, so parsing and expiry logic is exercised against genuine
    PKCS#12 and CMS structures rather than hand-written bytes."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ios = import_script(ROOT / "services" / "ios" / "signing.py")
        cls.openssl = shutil.which("openssl")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ios-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- fixture builders (real crypto) ----------

    def make_p12(self, password="pw", days=365, cn="Apple Distribution: Acme",
                 ou="TEAM123456"):
        """A genuine PKCS#12 built with the pinned cryptography package."""
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        import datetime as dtm

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, cn),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, ou),
        ])
        now = dtm.datetime.now(dtm.timezone.utc)
        cert = (x509.CertificateBuilder()
                .subject_name(subject).issuer_name(subject)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - dtm.timedelta(days=1))
                .not_valid_after(now + dtm.timedelta(days=days))
                .sign(key, hashes.SHA256()))
        blob = pkcs12.serialize_key_and_certificates(
            b"dist", key, cert, None,
            serialization.BestAvailableEncryption(password.encode())
            if password else serialization.NoEncryption())
        path = self.tmp / f"dist-{days}-{ou}.p12"
        path.write_bytes(blob)
        der = cert.public_bytes(serialization.Encoding.DER)
        return path, der

    def make_profile(self, *, app_id="TEAM123456.com.example.app",
                     teams=("TEAM123456",), days=365, name="Acme AppStore",
                     devices=None, get_task_allow=False, all_devices=False,
                     certs=(), sign=True):
        """A .mobileprovision: a CMS-SIGNED plist, not a bare plist."""
        import datetime as dtm, plistlib, uuid as uuidmod
        doc = {
            "Name": name, "UUID": str(uuidmod.uuid4()),
            "TeamIdentifier": list(teams),
            "ExpirationDate": dtm.datetime.now(dtm.timezone.utc) + dtm.timedelta(days=days),
            "Entitlements": {"application-identifier": app_id,
                             "get-task-allow": get_task_allow},
            "DeveloperCertificates": list(certs),
        }
        if devices:
            doc["ProvisionedDevices"] = list(devices)
        if all_devices:
            doc["ProvisionsAllDevices"] = True
        payload = plistlib.dumps(doc)

        out = self.tmp / f"{name.replace(' ', '_')}.mobileprovision"
        if sign and self.openssl:
            key = self.tmp / "signer.key"; crt = self.tmp / "signer.crt"
            plist_file = self.tmp / "payload.plist"
            plist_file.write_bytes(payload)
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                            "-keyout", str(key), "-out", str(crt), "-days", "2",
                            "-nodes", "-subj", "/CN=profile-signer"],
                           capture_output=True, check=True, timeout=120)
            proc = subprocess.run(["openssl", "cms", "-sign", "-in", str(plist_file),
                                   "-signer", str(crt), "-inkey", str(key),
                                   "-outform", "DER", "-nodetach", "-binary"],
                                  capture_output=True, check=False, timeout=120)
            if proc.returncode == 0 and proc.stdout:
                out.write_bytes(proc.stdout)
                return out
        out.write_bytes(payload)   # unsigned fallback
        return out

    # ---------- project readiness ----------

    def make_app(self, *, ios=True, pbxproj=True, bundle="com.example.app",
                 podfile=True, lock=True, extensions=(), style="Manual",
                 target="13.0"):
        root = self.tmp / "app"
        (root).mkdir(parents=True, exist_ok=True)
        (root / "pubspec.yaml").write_text(
            "name: app\nenvironment:\n  flutter: '>=3.0.0'\n", encoding="utf-8")
        if not ios:
            return root
        proj = root / "ios" / "Runner.xcodeproj"
        proj.mkdir(parents=True, exist_ok=True)
        (root / "ios" / "Runner").mkdir(parents=True, exist_ok=True)
        (root / "ios" / "Runner" / "Info.plist").write_text("<plist/>", encoding="utf-8")
        if podfile:
            (root / "ios" / "Podfile").write_text("platform :ios, '13.0'\n", encoding="utf-8")
        if lock:
            (root / "ios" / "Podfile.lock").write_text("PODFILE CHECKSUM: x\n", encoding="utf-8")
        if pbxproj:
            lines = [f"\t\t\t\tPRODUCT_BUNDLE_IDENTIFIER = {bundle};",
                     f"\t\t\t\tIPHONEOS_DEPLOYMENT_TARGET = {target};",
                     f"\t\t\t\tCODE_SIGN_STYLE = {style};"]
            lines += [f"\t\t\t\tPRODUCT_BUNDLE_IDENTIFIER = {e};" for e in extensions]
            (proj / "project.pbxproj").write_text("\n".join(lines), encoding="utf-8")
        return root

    def test_complete_ios_project_is_buildable(self) -> None:
        rep = self.ios.inspect_ios_project(self.make_app())
        self.assertTrue(rep.buildable, rep.blockers)
        self.assertEqual(rep.bundle_id, "com.example.app")
        self.assertEqual(rep.deployment_target, "13.0")
        self.assertTrue(rep.uses_manual_signing)

    def test_app_without_ios_directory_is_not_dispatched_to_macos(self) -> None:
        rep = self.ios.inspect_ios_project(self.make_app(ios=False))
        self.assertFalse(rep.buildable)
        self.assertTrue(any("no ios/" in b for b in rep.blockers), rep.blockers)

    def test_non_flutter_directory_is_rejected(self) -> None:
        empty = self.tmp / "empty"; empty.mkdir()
        rep = self.ios.inspect_ios_project(empty)
        self.assertFalse(rep.buildable)
        self.assertTrue(any("pubspec" in b for b in rep.blockers))

    def test_missing_pbxproj_blocks(self) -> None:
        rep = self.ios.inspect_ios_project(self.make_app(pbxproj=False))
        self.assertFalse(rep.buildable)

    def test_extension_bundle_ids_do_not_shadow_the_app(self) -> None:
        rep = self.ios.inspect_ios_project(self.make_app(
            bundle="com.example.app",
            extensions=("com.example.app.Widget", "com.example.app.Notify")))
        self.assertEqual(rep.bundle_id, "com.example.app")
        self.assertEqual(rep.extension_bundle_ids,
                         ["com.example.app.Notify", "com.example.app.Widget"])

    def test_automatic_signing_is_warned_about(self) -> None:
        rep = self.ios.inspect_ios_project(self.make_app(style="Automatic"))
        self.assertTrue(any("Automatic" in w for w in rep.warnings), rep.warnings)

    def test_unlocked_podfile_warns_but_does_not_block(self) -> None:
        rep = self.ios.inspect_ios_project(self.make_app(lock=False))
        self.assertTrue(rep.buildable)
        self.assertTrue(any("Podfile.lock" in w for w in rep.warnings))

    # ---------- profile parsing ----------

    def test_cms_signed_profile_parses(self) -> None:
        if not self.openssl:
            self.skipTest("openssl unavailable")
        p = self.make_profile()
        prof = self.ios.parse_provisioning_profile(p)
        # Proves the CMS wrapper was handled: a plain plist parser raises here.
        self.assertEqual(prof.bundle_id, "com.example.app")
        self.assertEqual(prof.team_ids, ["TEAM123456"])
        self.assertEqual(prof.distribution, self.ios.DISTRIBUTION_APP_STORE)
        self.assertFalse(prof.expired)

    def test_signed_profile_is_not_a_bare_plist(self) -> None:
        if not self.openssl:
            self.skipTest("openssl unavailable")
        import plistlib
        raw = self.make_profile().read_bytes()
        with self.assertRaises(Exception):
            plistlib.loads(raw)          # the trap this module exists to avoid
        self.assertEqual(
            self.ios.parse_provisioning_profile(
                self.make_profile()).bundle_id, "com.example.app")

    def test_expired_profile_is_detected(self) -> None:
        prof = self.ios.parse_provisioning_profile(self.make_profile(days=-5))
        self.assertTrue(prof.expired)
        self.assertLess(prof.days_until_expiry, 0)

    def test_distribution_type_inference(self) -> None:
        e = self.ios
        self.assertEqual(e.parse_provisioning_profile(
            self.make_profile(name="store")).distribution, e.DISTRIBUTION_APP_STORE)
        self.assertEqual(e.parse_provisioning_profile(
            self.make_profile(name="adhoc", devices=["d1"])).distribution,
            e.DISTRIBUTION_AD_HOC)
        self.assertEqual(e.parse_provisioning_profile(
            self.make_profile(name="dev", devices=["d1"], get_task_allow=True)
            ).distribution, e.DISTRIBUTION_DEVELOPMENT)
        self.assertEqual(e.parse_provisioning_profile(
            self.make_profile(name="ent", all_devices=True)).distribution,
            e.DISTRIBUTION_ENTERPRISE)

    def test_wildcard_app_id_matches(self) -> None:
        prof = self.ios.parse_provisioning_profile(
            self.make_profile(app_id="TEAM123456.com.example.*"))
        self.assertTrue(prof.matches_bundle_id("com.example.anything"))
        self.assertFalse(prof.matches_bundle_id("com.other.app"))

    def test_garbage_file_raises_a_clear_error(self) -> None:
        bad = self.tmp / "junk.mobileprovision"
        bad.write_bytes(b"\x00\x01 not a profile at all")
        with self.assertRaises(self.ios.SigningError):
            self.ios.parse_provisioning_profile(bad)

    # ---------- certificate ----------

    def test_p12_is_read_without_installing_it(self) -> None:
        path, _ = self.make_p12(password="pw", ou="TEAM123456")
        cert = self.ios.inspect_p12(path, "pw")
        self.assertEqual(cert.team_id, "TEAM123456")
        self.assertIn("Apple Distribution", cert.common_name)
        self.assertFalse(cert.expired)
        self.assertTrue(cert.sha1)

    def test_wrong_p12_password_is_a_clear_error(self) -> None:
        path, _ = self.make_p12(password="correct")
        with self.assertRaises(self.ios.SigningError) as ctx:
            self.ios.inspect_p12(path, "wrong")
        self.assertIn("password", str(ctx.exception).lower())

    def test_expired_certificate_is_detected(self) -> None:
        # not_valid_after in the past: built by backdating the window.
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        import datetime as dtm
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "old"),
                          x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "T1")])
        now = dtm.datetime.now(dtm.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(1)
                .not_valid_before(now - dtm.timedelta(days=400))
                .not_valid_after(now - dtm.timedelta(days=10))
                .sign(key, hashes.SHA256()))
        blob = pkcs12.serialize_key_and_certificates(
            b"x", key, cert, None, serialization.NoEncryption())
        p = self.tmp / "expired.p12"; p.write_bytes(blob)
        self.assertTrue(self.ios.inspect_p12(p, "").expired)

    # ---------- combined readiness ----------

    def test_matching_cert_and_profile_are_ready(self) -> None:
        if not self.openssl:
            self.skipTest("openssl unavailable")
        p12, der = self.make_p12(ou="TEAM123456")
        cert = self.ios.inspect_p12(p12, "pw")
        prof = self.ios.parse_provisioning_profile(self.make_profile(certs=[der]))
        r = self.ios.signing_readiness(bundle_id="com.example.app",
                                       team_id="TEAM123456",
                                       profile=prof, certificate=cert)
        self.assertTrue(r["ready"], r["blockers"])

    def test_bundle_id_mismatch_blocks_before_any_build(self) -> None:
        prof = self.ios.parse_provisioning_profile(self.make_profile())
        r = self.ios.signing_readiness(bundle_id="com.other.app", profile=prof,
                                       certificate=self.ios.inspect_p12(
                                           self.make_p12()[0], "pw"))
        self.assertFalse(r["ready"])
        self.assertTrue(any("bundle id" in b for b in r["blockers"]), r["blockers"])

    def test_certificate_absent_from_profile_blocks(self) -> None:
        if not self.openssl:
            self.skipTest("openssl unavailable")
        _, other_der = self.make_p12(ou="TEAM123456", cn="Someone Else")
        p12, _ = self.make_p12(ou="TEAM123456")
        cert = self.ios.inspect_p12(p12, "pw")
        prof = self.ios.parse_provisioning_profile(self.make_profile(certs=[other_der]))
        r = self.ios.signing_readiness(bundle_id="com.example.app", profile=prof,
                                       certificate=cert)
        self.assertFalse(r["ready"])
        self.assertTrue(any("not one of the certificates" in b for b in r["blockers"]))

    def test_adhoc_profile_rejected_for_app_store_distribution(self) -> None:
        prof = self.ios.parse_provisioning_profile(self.make_profile(devices=["d1"]))
        r = self.ios.signing_readiness(bundle_id="com.example.app", profile=prof,
                                       certificate=self.ios.inspect_p12(
                                           self.make_p12()[0], "pw"),
                                       distribution=self.ios.DISTRIBUTION_APP_STORE)
        self.assertFalse(r["ready"])
        self.assertTrue(any("app-store" in b for b in r["blockers"]))

    def test_team_id_mismatch_blocks(self) -> None:
        prof = self.ios.parse_provisioning_profile(self.make_profile())
        cert = self.ios.inspect_p12(self.make_p12(ou="OTHERTEAM")[0], "pw")
        r = self.ios.signing_readiness(bundle_id="com.example.app",
                                       team_id="TEAM123456", profile=prof,
                                       certificate=cert)
        self.assertFalse(r["ready"])
        self.assertTrue(any("OTHERTEAM" in b for b in r["blockers"]))

    def test_imminent_expiry_warns_without_blocking(self) -> None:
        prof = self.ios.parse_provisioning_profile(self.make_profile(days=3))
        cert = self.ios.inspect_p12(self.make_p12()[0], "pw")
        r = self.ios.signing_readiness(bundle_id="com.example.app", profile=prof,
                                       certificate=cert)
        self.assertTrue(any("expires in" in w for w in r["warnings"]), r["warnings"])

    def test_missing_material_is_a_blocker_not_a_crash(self) -> None:
        r = self.ios.signing_readiness(bundle_id="com.example.app")
        self.assertFalse(r["ready"])
        self.assertEqual(len(r["blockers"]), 2)

    # ---------- credential naming ----------

    def test_asc_key_alias_is_accepted_and_reported(self) -> None:
        # The vault declares APP_STORE_CONNECT_API_KEY; this phase names
        # APP_STORE_CONNECT_API_KEY_P8. Treating the alias as absent would be
        # indistinguishable from a genuinely missing credential.
        env = {"APPLE_TEAM_ID": "T", "APP_STORE_CONNECT_KEY_ID": "K",
               "APP_STORE_CONNECT_ISSUER_ID": "I",
               "APP_STORE_CONNECT_API_KEY": "p8-content",
               "APPLE_DISTRIBUTION_CERTIFICATE_P12_BASE64": "b64",
               "APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD": "pw"}
        r = self.ios.credential_readiness(env)
        self.assertTrue(r["ready"], r["missing"])
        self.assertEqual(r["aliases_used"][0]["found_as"], "APP_STORE_CONNECT_API_KEY")

    def test_genuinely_missing_apple_credentials_are_listed(self) -> None:
        r = self.ios.credential_readiness({"APPLE_TEAM_ID": "T"})
        self.assertFalse(r["ready"])
        self.assertIn("APPLE_DISTRIBUTION_CERTIFICATE_P12_BASE64", r["missing"])
        self.assertIn("APP_STORE_CONNECT_API_KEY_P8", r["missing"])


class GitHubAppBootstrapRegression(unittest.TestCase):
    """Phase B. The App JWT is proved real by VERIFYING its signature with the
    matching public key, and pagination/rate-limit behaviour is driven through
    a fake opener that mimics GitHub's actual response shapes."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.gh = import_script(ROOT / "services" / "github_app" / "bootstrap.py")
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.private_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        cls.public_pem = key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo).decode()

    def creds(self, app_id="123456"):
        return self.gh.AppCredentials(app_id=app_id, private_key_pem=self.private_pem)

    # ---- manifest ---------------------------------------------------------

    def test_manifest_declares_least_privilege_only(self) -> None:
        m = self.gh.app_manifest(name="UMC", base_url="https://x.test",
                                 webhook_url="https://x.test/webhook")
        perms = m["default_permissions"]
        self.assertEqual(perms.get("contents"), "read")
        self.assertEqual(perms.get("actions"), "write")
        for forbidden in ("administration", "members", "organization_administration"):
            self.assertNotIn(forbidden, perms)
        # No repository WRITE beyond actions, which exists only to dispatch.
        writes = {k for k, v in perms.items() if v in ("write", "admin")}
        self.assertEqual(writes, {"actions"}, writes)
        self.assertEqual(set(m["default_events"]), set(self.gh.SUBSCRIBED_EVENTS))
        self.assertFalse(m["public"])

    def test_instructions_reflect_the_manifest_not_a_hardcoded_list(self) -> None:
        m = self.gh.app_manifest(name="UMC", base_url="https://x.test",
                                 webhook_url="https://x.test/hook")
        text = self.gh.bootstrap_instructions(m, org="Shakhawat-Apps")
        self.assertIn("organizations/Shakhawat-Apps/settings/apps/new", text)
        for name, level in m["default_permissions"].items():
            self.assertIn(f"{name}: {level}", text)
        self.assertIn("GH_APP_ID", text)
        self.assertIn("GH_WEBHOOK_SECRET", text)

    # ---- credentials ------------------------------------------------------

    def test_credential_validation_catches_wrong_shapes(self) -> None:
        self.assertEqual(self.creds().validate(), [])
        bad = self.gh.AppCredentials(app_id="not-numeric", private_key_pem="nope")
        problems = bad.validate()
        self.assertTrue(any("numeric" in p for p in problems))
        self.assertTrue(any("PEM" in p for p in problems))
        pub_only = self.gh.AppCredentials(app_id="1", private_key_pem=self.public_pem)
        self.assertTrue(any("not a private key" in p for p in pub_only.validate()))

    def test_from_env_reads_key_from_path(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gh-"))
        try:
            pem = tmp / "app.pem"; pem.write_text(self.private_pem, encoding="utf-8")
            c = self.gh.AppCredentials.from_env(
                {"GH_APP_ID": "99", "GH_APP_PRIVATE_KEY_PATH": str(pem)})
            self.assertEqual(c.app_id, "99")
            self.assertEqual(c.validate(), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_from_env_names_what_is_missing(self) -> None:
        with self.assertRaises(self.gh.GitHubAppError) as ctx:
            self.gh.AppCredentials.from_env({})
        self.assertIn("GH_APP_ID", str(ctx.exception))

    # ---- the JWT ----------------------------------------------------------

    def test_jwt_signature_verifies_against_the_public_key(self) -> None:
        import jwt as pyjwt
        now = [1_700_000_000.0]
        token = self.gh.AppAuth(self.creds("4242"), clock=lambda: now[0]).jwt()
        # Decoding with the PUBLIC key proves real RS256 signing. A stub that
        # base64-encoded a payload would fail here.
        claims = pyjwt.decode(token, self.public_pem, algorithms=["RS256"],
                              options={"verify_exp": False})
        self.assertEqual(claims["iss"], "4242")
        self.assertEqual(claims["iat"], int(now[0]) - self.gh.JWT_BACKDATE_SECONDS)
        self.assertLessEqual(claims["exp"] - claims["iat"],
                             self.gh.MAX_JWT_LIFETIME_SECONDS)

    def test_jwt_iat_is_backdated_so_clock_skew_cannot_reject_it(self) -> None:
        import jwt as pyjwt
        now = [1_700_000_000.0]
        token = self.gh.AppAuth(self.creds(), clock=lambda: now[0]).jwt()
        claims = pyjwt.decode(token, self.public_pem, algorithms=["RS256"],
                              options={"verify_exp": False})
        self.assertLess(claims["iat"], now[0], "iat must be in the past")

    def test_jwt_lifetime_over_githubs_ceiling_is_refused(self) -> None:
        with self.assertRaises(self.gh.GitHubAppError):
            self.gh.AppAuth(self.creds()).jwt(lifetime=900)

    def test_wrong_public_key_fails_verification(self) -> None:
        import jwt as pyjwt
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        other_pub = other.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        token = self.gh.AppAuth(self.creds()).jwt()
        with self.assertRaises(Exception):
            pyjwt.decode(token, other_pub, algorithms=["RS256"],
                         options={"verify_exp": False})

    # ---- fake transport ---------------------------------------------------

    class Fake:
        """Mimics GitHub response shapes, including Link headers."""

        def __init__(self, routes):
            self.routes = routes
            self.calls = []

        def __call__(self, req, timeout=None):
            url = req.full_url
            self.calls.append((req.method, url))
            for pattern, handler in self.routes:
                if re.search(pattern, url):
                    return handler(req)
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)

    @staticmethod
    def resp(payload, headers=None, status=200):
        class R:
            def __init__(self):
                self.status = status
                self.headers = headers or {}
            def read(self): return json.dumps(payload).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return lambda req: R()

    def client(self, routes, **kw):
        return self.gh.GitHubAppClient(
            self.gh.AppAuth(self.creds()), opener=self.Fake(routes),
            sleeper=lambda s: None, **kw)

    def token_route(self, perms=None, selection="selected", expires_in=3600):
        import datetime as dtm
        exp = (dtm.datetime.now(dtm.timezone.utc)
               + dtm.timedelta(seconds=expires_in)).isoformat().replace("+00:00", "Z")
        return (r"/access_tokens", self.resp({
            "token": "ghs_" + "T" * 36, "expires_at": exp,
            "permissions": perms if perms is not None else {"contents": "read",
                                                            "actions": "write"},
            "repository_selection": selection}))

    # ---- installation tokens ---------------------------------------------

    def test_installation_token_is_parsed_and_never_repr_leaked(self) -> None:
        c = self.client([self.token_route()])
        tok = c.installation_token(7)
        self.assertTrue(tok.token.startswith("ghs_"))
        self.assertNotIn(tok.token, repr(tok), "token leaked through __repr__")
        self.assertIn("[REDACTED]", repr(tok))

    def test_token_is_cached_and_not_refetched(self) -> None:
        fake = self.Fake([self.token_route()])
        c = self.gh.GitHubAppClient(self.gh.AppAuth(self.creds()), opener=fake,
                                    sleeper=lambda s: None)
        c.installation_token(7); c.installation_token(7)
        self.assertEqual(sum(1 for m, u in fake.calls if "access_tokens" in u), 1)

    def test_token_is_renewed_before_it_expires_mid_clone(self) -> None:
        # A token expiring in 2 minutes must be replaced, not handed out: a
        # token that dies during a clone fails the clone.
        fake = self.Fake([self.token_route(expires_in=120)])
        c = self.gh.GitHubAppClient(self.gh.AppAuth(self.creds()), opener=fake,
                                    sleeper=lambda s: None)
        c.installation_token(7); c.installation_token(7)
        self.assertEqual(sum(1 for m, u in fake.calls if "access_tokens" in u), 2)

    def test_scoped_token_request_is_not_cached(self) -> None:
        fake = self.Fake([self.token_route()])
        c = self.gh.GitHubAppClient(self.gh.AppAuth(self.creds()), opener=fake,
                                    sleeper=lambda s: None)
        c.installation_token(7, repositories=["a"])
        c.installation_token(7, repositories=["b"])
        self.assertEqual(sum(1 for m, u in fake.calls if "access_tokens" in u), 2)

    def test_token_response_without_a_token_is_an_error(self) -> None:
        c = self.client([(r"/access_tokens", self.resp({"expires_at": "x"}))])
        with self.assertRaises(self.gh.GitHubAppError):
            c.installation_token(7)

    # ---- permissions ------------------------------------------------------

    def test_permission_verification_reports_missing_by_name(self) -> None:
        c = self.client([self.token_route(perms={"contents": "read"})])
        tok = c.installation_token(7)
        v = c.verify_permissions(tok)
        self.assertFalse(v["ok"])
        self.assertEqual(v["missing"], ["actions"])

    def test_insufficient_permission_level_is_distinguished_from_missing(self) -> None:
        c = self.client([self.token_route(perms={"contents": "read",
                                                 "actions": "read"})])
        v = c.verify_permissions(c.installation_token(7))
        self.assertFalse(v["ok"])
        self.assertEqual(v["missing"], [])
        self.assertEqual(v["insufficient"][0]["permission"], "actions")

    def test_sufficient_permissions_pass(self) -> None:
        c = self.client([self.token_route()])
        self.assertTrue(c.verify_permissions(c.installation_token(7))["ok"])

    # ---- pagination -------------------------------------------------------

    def test_pagination_follows_link_rel_next_not_a_page_counter(self) -> None:
        page2 = "https://api.github.com/app/installations?per_page=100&page=2"
        routes = [
            (r"page=2", self.resp([{"id": 3}, {"id": 4}])),
            (r"/app/installations(?:\?|$)", self.resp(
                [{"id": 1}, {"id": 2}], headers={"Link": f'<{page2}>; rel="next"'})),
        ]
        c = self.client(routes)
        ids = [i["id"] for i in c.list_installations()]
        self.assertEqual(ids, [1, 2, 3, 4], "Link-based pagination dropped a page")

    def test_installation_repositories_unwrap_the_repositories_key(self) -> None:
        routes = [
            self.token_route(),
            (r"/installation/repositories", self.resp(
                {"total_count": 2, "repositories": [
                    {"id": 10, "full_name": "o/a", "default_branch": "main"},
                    {"id": 11, "full_name": "o/b", "default_branch": "main"}]})),
        ]
        repos = self.client(routes).list_installation_repositories(7)
        self.assertEqual([r["full_name"] for r in repos], ["o/a", "o/b"])

    # ---- discovery --------------------------------------------------------

    def test_discovery_deduplicates_a_repo_reachable_twice(self) -> None:
        # A repo visible through two installations must register once.
        routes = [
            (r"/app/installations(?:\?|$)", self.resp([{"id": 1}, {"id": 2}])),
            self.token_route(),
            (r"/installation/repositories", self.resp(
                {"repositories": [{"id": 10, "full_name": "o/shared",
                                   "default_branch": "main"}]})),
        ]
        found = self.client(routes).discover_repositories()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["full_name"], "o/shared")

    def test_an_inaccessible_installation_does_not_abort_discovery(self) -> None:
        def forbidden(req):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden",
                                         {"x-ratelimit-remaining": "4999"}, None)
        calls = {"n": 0}

        def repos(req):
            calls["n"] += 1
            if calls["n"] == 1:
                return forbidden(req)
            return self.resp({"repositories": [
                {"id": 20, "full_name": "o/ok", "default_branch": "main"}]})(req)

        routes = [(r"/app/installations(?:\?|$)", self.resp([{"id": 1}, {"id": 2}])),
                  self.token_route(),
                  (r"/installation/repositories", repos)]
        found = self.client(routes).discover_repositories()
        self.assertEqual([r["full_name"] for r in found], ["o/ok"])

    # ---- rate limiting and permanent failures -----------------------------

    def test_exhausted_rate_limit_is_retried(self) -> None:
        state = {"n": 0}

        def flaky(req):
            state["n"] += 1
            if state["n"] == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 403, "rate limited",
                    {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1"}, None)
            return self.resp([{"id": 1}])(req)

        c = self.client([(r"/app/installations", flaky)])
        self.assertEqual([i["id"] for i in c.list_installations()], [1])
        self.assertEqual(state["n"], 2)

    def test_permission_403_is_never_retried(self) -> None:
        state = {"n": 0}

        def denied(req):
            state["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden",
                                         {"x-ratelimit-remaining": "4999"}, None)

        c = self.client([(r"/app/installations", denied)], max_attempts=5)
        with self.assertRaises(self.gh.PermanentAuthError):
            c.list_installations()
        self.assertEqual(state["n"], 1, "a permissions 403 must not be retried")

    def test_404_installation_lookup_returns_none(self) -> None:
        c = self.client([])
        self.assertIsNone(c.installation_for("nobody", "nothing"))

    # ---- onboarding -------------------------------------------------------

    def test_onboarding_plan_is_idempotent(self) -> None:
        discovered = [{"full_name": "o/a", "default_branch": "main"},
                      {"full_name": "o/b", "default_branch": "main"}]
        plan = self.gh.plan_onboarding(discovered, already_registered=["O/A"])
        self.assertEqual(plan["to_onboard"], ["o/b"])
        self.assertEqual(plan["already_registered"], ["o/a"])
        self.assertEqual(plan["counts"]["already_registered"], 1)

    def test_archived_and_empty_repositories_are_skipped_with_reasons(self) -> None:
        discovered = [{"full_name": "o/arch", "default_branch": "main", "archived": True},
                      {"full_name": "o/empty", "default_branch": None},
                      {"full_name": "o/good", "default_branch": "main"}]
        plan = self.gh.plan_onboarding(discovered, [])
        self.assertEqual(plan["to_onboard"], ["o/good"])
        reasons = {s["repository"]: s["reason"] for s in plan["skipped"]}
        self.assertEqual(reasons["o/arch"], "archived")
        self.assertIn("default branch", reasons["o/empty"])

    # ---- readiness --------------------------------------------------------

    def test_readiness_reports_names_only(self) -> None:
        r = self.gh.readiness({"GH_APP_ID": "1", "GH_APP_PRIVATE_KEY": "pem-body",
                               "GH_WEBHOOK_SECRET": "s"})
        self.assertTrue(r["ready"])
        self.assertNotIn("pem-body", json.dumps(r))
        self.assertFalse(self.gh.readiness({})["ready"])
        self.assertEqual(len(self.gh.readiness({})["missing"]), 3)

    def test_redaction_covers_app_secrets(self) -> None:
        self.assertIn("[REDACTED]", self.gh.redact("ghs_" + "A" * 36))
        dash = "-" * 5
        self.assertIn("[REDACTED]", self.gh.redact(
            f"{dash}BEGIN RSA PRIVATE KEY{dash}\nbody\n{dash}END RSA PRIVATE KEY{dash}"))


class DatabaseMigrationRegression(unittest.TestCase):
    """Phase 7. Runner logic is driven through a recording connection double;
    live Postgres tests are SKIPPED (never faked) unless DATABASE_URL is set."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mig = import_script(ROOT / "services" / "db" / "migrations.py")
        cls.schema_dir = ROOT / "services" / "db" / "schema"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mig-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, sql):
        p = self.tmp / name
        p.write_text(sql, encoding="utf-8")
        return p

    class FakeCursor:
        def __init__(self, owner): self.owner = owner
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None):
            self.owner.executed.append((sql, params))
            if self.owner.fail_on and self.owner.fail_on in sql:
                raise RuntimeError("deliberate SQL failure")
        def fetchone(self):
            if self.owner.executed and "pg_try_advisory_lock" in self.owner.executed[-1][0]:
                return (self.owner.lock_granted,)
            return (0,)
        def fetchall(self): return list(self.owner.rows)

    class FakeConn:
        def __init__(self, rows=(), fail_on=None, lock_granted=True):
            self.executed = []
            self.rows = rows
            self.fail_on = fail_on
            self.lock_granted = lock_granted
            self.commits = 0
            self.rollbacks = 0
        def cursor(self): return DatabaseMigrationRegression.FakeCursor(self)
        def commit(self): self.commits += 1
        def rollback(self): self.rollbacks += 1

    def runner(self, **kw):
        conn = self.FakeConn(**kw)
        return self.mig.MigrationRunner(conn, clock=lambda: 1000.0), conn

    # ---- shipped schema --------------------------------------------------

    def test_shipped_schema_discovers_and_orders(self) -> None:
        migs = self.mig.discover_migrations(self.schema_dir)
        self.assertEqual([m.version for m in migs], [1, 2, 3])
        self.assertEqual(migs[0].name, "core_registry")

    def test_shipped_schema_has_no_unguarded_destructive_statements(self) -> None:
        for m in self.mig.discover_migrations(self.schema_dir):
            self.assertFalse(m.allows_destructive, f"{m.identifier} allows destruction")
            self.assertEqual(self.mig.validate_migration_sql(m.up_sql, identifier=m.identifier), [])

    def test_shipped_schema_stores_no_credential_values(self) -> None:
        sql = "\n".join(p.read_text(encoding="utf-8")
                        for p in sorted(self.schema_dir.glob("*.sql"))).lower()
        self.assertIn("credential_metadata", sql)
        # A value column would make leaking a secret into the DB possible.
        for forbidden in ("secret_value", "credential_value", "private_key", "password "):
            self.assertNotIn(forbidden, sql, f"schema may store {forbidden!r}")

    # ---- naming and parsing ---------------------------------------------

    def test_bad_filenames_are_rejected(self) -> None:
        for name in ("1_foo.sql", "0001-foo.sql", "0001_Foo.sql", "foo.sql"):
            p = self.write(name, "CREATE TABLE t (id INT);")
            with self.assertRaises(self.mig.MigrationError, msg=name):
                self.mig.parse_migration(p)

    def test_duplicate_version_is_refused(self) -> None:
        self.write("0001_a.sql", "CREATE TABLE a (id INT);")
        self.write("0001_b.sql", "CREATE TABLE b (id INT);")
        with self.assertRaises(self.mig.MigrationError) as ctx:
            self.mig.discover_migrations(self.tmp)
        self.assertIn("duplicate migration version", str(ctx.exception))

    def test_down_section_is_parsed(self) -> None:
        p = self.write("0001_x.sql",
                       "CREATE TABLE x (id INT);\n-- +down\n-- +allow-destructive\nDROP TABLE x;")
        m = self.mig.parse_migration(p)
        self.assertIsNotNone(m.down_sql)
        self.assertIn("DROP TABLE x", m.down_sql)
        self.assertFalse(m.allows_destructive, "the up section is non-destructive")

    # ---- destructive guard ----------------------------------------------

    def test_destructive_up_without_optin_is_refused(self) -> None:
        for stmt in ("DROP TABLE users;", "TRUNCATE users;", "DELETE FROM users;"):
            p = self.write("0001_d.sql", f"{stmt}")
            with self.assertRaises(self.mig.MigrationError, msg=stmt):
                self.mig.parse_migration(p)
            p.unlink()

    def test_destructive_with_explicit_optin_is_allowed(self) -> None:
        p = self.write("0001_d.sql", "-- +allow-destructive\nDROP TABLE old_thing;")
        self.assertTrue(self.mig.parse_migration(p).allows_destructive)

    def test_concurrent_index_requires_no_transaction_directive(self) -> None:
        p = self.write("0001_i.sql", "CREATE INDEX CONCURRENTLY i ON t (c);")
        with self.assertRaises(self.mig.MigrationError) as ctx:
            self.mig.parse_migration(p)
        self.assertIn("no-transaction", str(ctx.exception))
        p.write_text("-- +no-transaction\nCREATE INDEX CONCURRENTLY i ON t (c);",
                     encoding="utf-8")
        self.assertFalse(self.mig.parse_migration(p).transactional)

    # ---- checksum pinning ------------------------------------------------

    def test_editing_an_applied_migration_raises_drift(self) -> None:
        p = self.write("0001_a.sql", "CREATE TABLE a (id INT);")
        original = self.mig.parse_migration(p)
        applied = [self.mig.AppliedMigration(1, original.identifier,
                                             original.checksum, 1.0)]
        self.assertEqual(self.mig.plan([original], applied)["pending"], [])
        p.write_text("CREATE TABLE a (id BIGINT);", encoding="utf-8")
        edited = self.mig.parse_migration(p)
        with self.assertRaises(self.mig.ChecksumDrift) as ctx:
            self.mig.plan([edited], applied)
        self.assertIn("0001_a", str(ctx.exception))

    def test_checksum_ignores_line_endings_and_trailing_space(self) -> None:
        # A CRLF checkout must not read as drift, or every deploy from a
        # different machine would be blocked.
        lf = "CREATE TABLE t (id INT);" + chr(10)
        crlf = "CREATE TABLE t (id INT);   " + chr(13) + chr(10)
        self.assertEqual(self.mig.checksum_sql(lf), self.mig.checksum_sql(crlf))
        self.assertNotEqual(self.mig.checksum_sql(lf),
                            self.mig.checksum_sql("CREATE TABLE t (id BIGINT);"))

    # ---- planning --------------------------------------------------------

    def test_plan_reports_pending_and_current_version(self) -> None:
        migs = self.mig.discover_migrations(self.schema_dir)
        applied = [self.mig.AppliedMigration(1, migs[0].identifier,
                                             migs[0].checksum, 1.0)]
        p = self.mig.plan(migs, applied)
        self.assertEqual(p["current_version"], 1)
        self.assertEqual(p["target_version"], 3)
        self.assertEqual(len(p["pending"]), 2)
        self.assertTrue(p["clean"])

    def test_out_of_order_pending_version_is_flagged(self) -> None:
        # Two branches allocating versions independently produce a schema that
        # differs from one migrated in numeric order.
        a = self.mig.parse_migration(self.write("0001_a.sql", "CREATE TABLE a (id INT);"))
        b = self.mig.parse_migration(self.write("0002_b.sql", "CREATE TABLE b (id INT);"))
        applied = [self.mig.AppliedMigration(2, b.identifier, b.checksum, 1.0)]
        p = self.mig.plan([a, b], applied)
        self.assertEqual(p["out_of_order"], [1])
        self.assertFalse(p["clean"])

    def test_applied_migration_with_no_file_is_flagged(self) -> None:
        a = self.mig.parse_migration(self.write("0001_a.sql", "CREATE TABLE a (id INT);"))
        applied = [self.mig.AppliedMigration(1, a.identifier, a.checksum, 1.0),
                   self.mig.AppliedMigration(9, "0009_gone", "deadbeef", 2.0)]
        p = self.mig.plan([a], applied)
        self.assertEqual(p["orphaned_applied"], [9])
        self.assertFalse(p["clean"])

    # ---- runner ----------------------------------------------------------

    def test_apply_records_each_migration_and_commits_separately(self) -> None:
        runner, conn = self.runner()
        migs = self.mig.discover_migrations(self.schema_dir)
        results = runner.apply(migs)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r["applied"] for r in results))
        # Per-migration commits, not one wrapping transaction.
        self.assertEqual(conn.commits, 3)
        inserts = [s for s, _ in conn.executed if "INSERT INTO schema_migrations" in s]
        self.assertEqual(len(inserts), 3)

    def test_dry_run_executes_no_sql(self) -> None:
        runner, conn = self.runner()
        res = runner.apply(self.mig.discover_migrations(self.schema_dir), dry_run=True)
        self.assertTrue(all(r["dry_run"] for r in res))
        self.assertEqual(conn.executed, [])
        self.assertEqual(conn.commits, 0)

    def test_failure_rolls_back_and_stops(self) -> None:
        # Later migrations assume the schema the failed one would have made.
        runner, conn = self.runner(fail_on="build_jobs")
        migs = self.mig.discover_migrations(self.schema_dir)
        with self.assertRaises(RuntimeError):
            runner.apply(migs)
        self.assertEqual(conn.rollbacks, 1)
        self.assertNotIn("webhook_deliveries",
                         " ".join(s for s, _ in conn.executed),
                         "a later migration ran after a failure")

    def test_rollback_requires_a_down_section(self) -> None:
        runner, _ = self.runner()
        forward_only = self.mig.parse_migration(
            self.write("0001_f.sql", "CREATE TABLE f (id INT);"))
        with self.assertRaises(self.mig.MigrationError) as ctx:
            runner.rollback(forward_only)
        self.assertIn("forward migration", str(ctx.exception))

    def test_rollback_runs_down_and_removes_the_row(self) -> None:
        runner, conn = self.runner()
        m = self.mig.parse_migration(self.write(
            "0001_r.sql",
            "CREATE TABLE r (id INT);\n-- +down\n-- +allow-destructive\nDROP TABLE r;"))
        runner.rollback(m)
        joined = " ".join(s for s, _ in conn.executed)
        self.assertIn("DROP TABLE r", joined)
        self.assertIn("DELETE FROM schema_migrations", joined)

    # ---- locking ---------------------------------------------------------

    def test_advisory_lock_is_session_scoped_and_released(self) -> None:
        runner, conn = self.runner()
        self.assertTrue(runner.acquire_lock())
        runner.release_lock()
        sqls = " ".join(s for s, _ in conn.executed)
        self.assertIn("pg_try_advisory_lock", sqls)
        self.assertIn("pg_advisory_unlock", sqls)

    def test_a_held_lock_blocks_the_second_runner(self) -> None:
        runner, _ = self.runner(lock_granted=False)
        self.assertFalse(runner.acquire_lock(timeout=0))

    def test_migrate_refuses_when_the_lock_is_held(self) -> None:
        runner, _ = self.runner(lock_granted=False)
        with self.assertRaises(self.mig.MigrationError) as ctx:
            runner.migrate(self.schema_dir, lock_timeout=0)
        self.assertIn("advisory lock", str(ctx.exception))

    def test_migrate_releases_the_lock_even_on_failure(self) -> None:
        runner, conn = self.runner(fail_on="repositories")
        with self.assertRaises(RuntimeError):
            runner.migrate(self.schema_dir)
        self.assertIn("pg_advisory_unlock", " ".join(s for s, _ in conn.executed))

    # ---- readiness / live ------------------------------------------------

    def test_readiness_is_honest_about_a_missing_database(self) -> None:
        r = self.mig.readiness({})
        self.assertFalse(r["ready"])
        self.assertFalse(r["database_url_configured"])
        self.assertIn("skipped, not faked", r["note"])

    def test_connection_from_env_returns_none_without_a_url(self) -> None:
        self.assertIsNone(self.mig.connection_from_env({}))

    def test_live_postgres_migration(self) -> None:
        conn = self.mig.connection_from_env()
        if conn is None:
            self.skipTest("DATABASE_URL unset; live migration not faked "
                          "(set DATABASE_URL to a disposable Postgres to run)")
        try:
            runner = self.mig.MigrationRunner(conn)
            result = runner.migrate(self.schema_dir)
            self.assertEqual(result["to_version"], 3)
            applied = {a.version for a in runner.applied()}
            self.assertEqual(applied, {1, 2, 3})
            # Idempotency: a second run applies nothing.
            again = runner.migrate(self.schema_dir)
            self.assertEqual(again["applied"], [])
        finally:
            conn.close()


class CredentialContractRegression(unittest.TestCase):
    """Credential names declared by the vault must match what adapters and
    workflows actually READ.

    This class exists because of a real defect: HUAWEI_SERVICE_ACCOUNT_JSON was
    declared as a required shared credential while scripts/store_huawei_deploy.py
    reads HUAWEI_CLIENT_ID/HUAWEI_CLIENT_SECRET and nothing anywhere reads the
    service-account name. Configuring it could never have enabled Huawei, and no
    existing check could see the gap - the vault was consistent with itself and
    the adapter was consistent with itself.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.vp = import_script(ROOT / "services" / "vault" / "provisioner.py")
        # Adapters AND services: GH_APP_* are read by services/github_app, not
        # by a store adapter, so scanning only scripts/ reports them as orphans.
        cls.scripts = (sorted((ROOT / "scripts").glob("store_*.py"))
                       + sorted((ROOT / "services").rglob("*.py")))
        cls.workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

    def env_names_read_by_scripts(self) -> set[str]:
        """Every environment key the adapters and services read.

        Two access shapes must both be recognised: store adapters use
        os.environ.get("NAME"), while services read through an injected
        `env` mapping as env.get("NAME"). Scanning for only the first
        reports every service-consumed credential as an orphan.
        """
        names: set[str] = set()
        pat = re.compile(
            r'(?:os\.environ|\benv)(?:\.get)?[\(\[]\s*["\']([A-Z][A-Z0-9_]+)["\']')
        for path in self.scripts:
            names |= set(pat.findall(path.read_text(encoding="utf-8")))
        return names

    def secret_names_used_by_workflows(self) -> set[str]:
        names: set[str] = set()
        pat = re.compile(r"secrets\.([A-Z][A-Z0-9_]+)")
        for path in self.workflows:
            names |= set(pat.findall(path.read_text(encoding="utf-8")))
        return names

    def test_adapters_read_huawei_client_pair_not_service_account(self) -> None:
        read = self.env_names_read_by_scripts()
        self.assertIn("HUAWEI_CLIENT_ID", read)
        self.assertIn("HUAWEI_CLIENT_SECRET", read)
        self.assertNotIn("HUAWEI_SERVICE_ACCOUNT_JSON", read,
                         "if an adapter now reads this, remove it from "
                         "UNCONSUMED_CREDENTIALS")

    def test_every_unconsumed_credential_is_genuinely_unconsumed(self) -> None:
        # Guards the inverse: a name listed as unconsumed that something DOES
        # read would make the readiness report lie in the other direction.
        read = self.env_names_read_by_scripts() | self.secret_names_used_by_workflows()
        for name in self.vp.UNCONSUMED_CREDENTIALS:
            if name == "IOS_TEAM_ID":
                # Declared in reusable-ios.yml's secrets block but never
                # referenced as secrets.IOS_TEAM_ID; that is the known defect.
                continue
            self.assertNotIn(name, read,
                             f"{name} is marked unconsumed but is actually read")

    def test_no_shared_credential_is_silently_unreachable(self) -> None:
        """Every REQUIRED shared credential must be read by something.

        A required name that nothing reads is dead weight at best and, as with
        Huawei, actively misleading at worst.
        """
        read = self.env_names_read_by_scripts() | self.secret_names_used_by_workflows()
        orphans = []
        for spec in self.vp.SHARED_CREDENTIALS:
            if spec.name in self.vp.UNCONSUMED_CREDENTIALS:
                continue
            if spec.name in read:
                continue
            # Apple/ASC names reach the build through workflow env, which the
            # secrets. scan already covers; anything still unmatched is real.
            orphans.append(spec.name)
        self.assertEqual(
            orphans, [],
            "shared credentials declared required but read by no adapter or "
            f"workflow: {orphans}")

    def test_readiness_flags_configured_but_unused(self) -> None:
        r = self.vp.Provisioner(
            self.vp.EnvVault({"HUAWEI_SERVICE_ACCOUNT_JSON": "{}"}), None).readiness()
        self.assertIn("HUAWEI_SERVICE_ACCOUNT_JSON", r["configured_but_unused"])

    def test_huawei_client_secret_is_declared_required(self) -> None:
        names = {s.name for s in self.vp.SHARED_CREDENTIALS}
        self.assertIn("HUAWEI_CLIENT_SECRET", names,
                      "the adapter reads it, so the vault must require it")

    def test_workflow_secret_names_are_all_declared_somewhere(self) -> None:
        """A workflow referencing a secret the vault does not know about is a
        name that can never be provisioned by the bulk tool."""
        # Declared names include aliases: an alias is an accepted spelling
        # of a declared credential, not an unknown secret.
        known = set(self.vp.ALL_CREDENTIALS) | set(self.vp.CREDENTIAL_ALIASES)
        # Infrastructure-level names owned by the platform, not per-provider.
        infra = {"PLATFORM_REPO_TOKEN", "APP_REPO_TOKEN", "GITHUB_TOKEN",
                 "APP_STORE_CONNECT_API_KEY", "APP_STORE_CONNECT_API_KEY_P8",
                 "APPLE_DISTRIBUTION_CERTIFICATE_P12_BASE64",
                 "APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD",
                 "IOS_GOOGLESERVICE_INFO_PLIST_BASE64",
                 "GOOGLE_PLAY_WIF_PROVIDER", "GOOGLE_PLAY_WIF_SERVICE_ACCOUNT",
                 "ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_CONTENT_BASE64",
                 "SAMSUNG_SELLER_ID", "AMAZON_CLIENT_ID", "AMAZON_CLIENT_SECRET",
                 "FIREBASE_SERVICE_ACCOUNT_JSON"}
        unknown = sorted(self.secret_names_used_by_workflows() - known - infra)
        self.assertEqual(unknown, [],
                         f"workflows reference undeclared secrets: {unknown}")


class ComplianceScannerRegression(unittest.TestCase):
    """Phase 12. Each rule is proved by a fixture app that violates it, and
    each PASS by one that satisfies it."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cs = import_script(ROOT / "services" / "compliance" / "scanner.py")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="comp-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def app(self, *, perms=(), deps=(), plist=None, privacy_manifest=False):
        import plistlib
        (self.tmp / "pubspec.yaml").write_text(
            "name: a\ndependencies:\n  flutter:\n    sdk: flutter\n"
            + "".join(f"  {d}: any\n" for d in deps), encoding="utf-8")
        man = self.tmp / "android/app/src/main"
        man.mkdir(parents=True, exist_ok=True)
        (man / "AndroidManifest.xml").write_text(
            "<manifest>" + "".join(
                f'<uses-permission android:name="android.permission.{p}"/>' for p in perms)
            + "</manifest>", encoding="utf-8")
        ios = self.tmp / "ios/Runner"
        ios.mkdir(parents=True, exist_ok=True)
        (ios / "Info.plist").write_bytes(plistlib.dumps(
            plist if plist is not None else {"ITSAppUsesNonExemptEncryption": False}))
        if privacy_manifest:
            (ios / "PrivacyInfo.xcprivacy").write_text("<plist/>", encoding="utf-8")
        return self.tmp

    def rules(self, report, status=None, store=None):
        return {f["rule"] for f in report["findings"]
                if (status is None or f["status"] == status)
                and (store is None or f["store"] == store)}

    def test_restricted_permission_needs_human_review(self) -> None:
        r = self.cs.scan(self.app(perms=["SCHEDULE_EXACT_ALARM"]))
        self.assertIn("restricted_permission", self.rules(r, self.cs.HUMAN, "google_play"))
        self.assertTrue(r["submission_blocked"]["google_play"])

    def test_obsolete_permission_warns(self) -> None:
        r = self.cs.scan(self.app(perms=["WRITE_EXTERNAL_STORAGE"]))
        self.assertIn("obsolete_permission", self.rules(r, self.cs.WARNING))

    def test_location_permission_implies_data_safety_entry(self) -> None:
        r = self.cs.scan(self.app(perms=["ACCESS_FINE_LOCATION"]))
        msg = next(f["message"] for f in r["findings"] if f["rule"] == "data_safety_permissions")
        self.assertIn("Location (precise)", msg)

    def test_missing_privacy_manifest_fails_app_store(self) -> None:
        r = self.cs.scan(self.app(deps=["shared_preferences"]))
        self.assertIn("privacy_manifest", self.rules(r, self.cs.FAIL, "app_store"))
        self.assertEqual(r["store_status"]["app_store"], self.cs.FAIL)

    def test_present_privacy_manifest_passes(self) -> None:
        r = self.cs.scan(self.app(deps=["shared_preferences"], privacy_manifest=True))
        self.assertIn("privacy_manifest", self.rules(r, self.cs.PASS))

    def test_plugin_without_usage_description_is_flagged(self) -> None:
        r = self.cs.scan(self.app(deps=["image_picker"]))
        msg = next(f["message"] for f in r["findings"] if f["rule"] == "usage_description")
        self.assertIn("NSPhotoLibraryUsageDescription", msg)

    def test_plugin_with_usage_description_is_not_flagged(self) -> None:
        r = self.cs.scan(self.app(deps=["geolocator"], plist={
            "NSLocationWhenInUseUsageDescription": "Shows prayer times for your city",
            "ITSAppUsesNonExemptEncryption": False}))
        self.assertNotIn("usage_description", self.rules(r))

    def test_empty_usage_description_fails(self) -> None:
        r = self.cs.scan(self.app(plist={"NSCameraUsageDescription": "",
                                         "ITSAppUsesNonExemptEncryption": False}))
        self.assertIn("usage_description_quality", self.rules(r, self.cs.FAIL))

    def test_google_login_without_apple_login_fails(self) -> None:
        r = self.cs.scan(self.app(deps=["google_sign_in"]))
        self.assertIn("sign_in_with_apple", self.rules(r, self.cs.FAIL))
        ok = self.cs.scan(self.app(deps=["google_sign_in", "sign_in_with_apple"]))
        self.assertIn("sign_in_with_apple", self.rules(ok, self.cs.PASS))

    def test_ads_sdk_changes_ads_declaration(self) -> None:
        self.assertIn("ads_declaration", self.rules(self.cs.scan(self.app()), self.cs.PASS))
        r = self.cs.scan(self.app(deps=["google_mobile_ads"]))
        self.assertIn("ads_declaration", self.rules(r, self.cs.HUMAN))

    def test_unset_export_compliance_warns(self) -> None:
        r = self.cs.scan(self.app(plist={}))
        self.assertIn("export_compliance", self.rules(r, self.cs.WARNING))

    def test_clean_app_is_not_blocked(self) -> None:
        r = self.cs.scan(self.app(perms=["INTERNET"]))
        self.assertFalse(any(r["submission_blocked"].values()), r["findings"])

    def test_every_finding_cites_evidence(self) -> None:
        r = self.cs.scan(self.app(perms=["SCHEDULE_EXACT_ALARM"],
                                  deps=["image_picker", "firebase_analytics"]))
        for f in r["findings"]:
            self.assertTrue(f["evidence"], f)

    def test_scanner_never_claims_a_declaration_is_correct(self) -> None:
        # Intent-dependent rules may never resolve to PASS on presence alone.
        r = self.cs.scan(self.app(perms=["ACCESS_FINE_LOCATION"], deps=["firebase_analytics"]))
        for f in r["findings"]:
            if f["rule"] in ("data_safety_permissions", "sdk_data_collection"):
                self.assertEqual(f["status"], self.cs.HUMAN)


class CredentialAliasRegression(unittest.TestCase):
    """A configured alias is a valid credential. The auditor previously told
    the operator that APPLE_DISTRIBUTION_CERTIFICATE_P12_BASE64 - the exact
    name build-ios-ipa.yml reads - was a misspelling, and that IOS_P12_PASSWORD
    was unrecognised while being the only place the .p12 password lived."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.vp = import_script(ROOT / "services" / "vault" / "provisioner.py")
        cls.ios = import_script(ROOT / "services" / "ios" / "signing.py")

    def test_workflow_read_apple_names_are_not_called_typos(self) -> None:
        r = self.vp.audit_secret_names(
            ["APPLE_DISTRIBUTION_CERTIFICATE_P12_BASE64", "IOS_P12_PASSWORD"], expect=[])
        self.assertEqual(r["probable_typos"], [], r["probable_typos"])
        self.assertEqual(r["unknown"], [])

    def test_alias_is_reported_and_satisfies_its_canonical(self) -> None:
        r = self.vp.audit_secret_names(
            ["IOS_P12_PASSWORD"], expect=["APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD"])
        self.assertEqual(r["missing_expected"], [])
        self.assertEqual(r["aliases_used"][0]["satisfies"],
                         "APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD")

    def test_genuine_typo_is_still_caught_alongside_aliases(self) -> None:
        r = self.vp.audit_secret_names(["IOS_P12_PASSWORD", "HUWAEI_CLIENT_ID"], expect=[])
        self.assertEqual([t["configured"] for t in r["probable_typos"]], ["HUWAEI_CLIENT_ID"])

    def test_every_alias_targets_a_declared_credential(self) -> None:
        for alias, target in self.vp.CREDENTIAL_ALIASES.items():
            self.assertIn(target, self.vp.ALL_CREDENTIALS, f"{alias} -> {target}")

    def test_ios_readiness_accepts_the_p12_password_alias(self) -> None:
        env = {"APPLE_TEAM_ID": "T", "APP_STORE_CONNECT_KEY_ID": "K",
               "APP_STORE_CONNECT_ISSUER_ID": "I", "APP_STORE_CONNECT_API_KEY": "p8",
               "APPLE_DISTRIBUTION_CERTIFICATE_P12_BASE64": "b64",
               "IOS_P12_PASSWORD": "pw"}
        r = self.ios.credential_readiness(env)
        self.assertTrue(r["ready"], r["missing"])
        self.assertIn({"canonical": "APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD",
                       "found_as": "IOS_P12_PASSWORD"}, r["aliases_used"])

    def test_keychain_import_reads_the_alias(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "build-ios-ipa.yml").read_text(encoding="utf-8")
        self.assertIn("secrets.APPLE_DISTRIBUTION_CERTIFICATE_PASSWORD || "
                      "secrets.IOS_P12_PASSWORD", wf)
        self.assertIn("IOS_P12_PASSWORD: ${{ secrets.IOS_P12_PASSWORD }}", wf)

    def test_unconsumed_gcp_names_are_reported_as_unused(self) -> None:
        r = self.vp.Provisioner(self.vp.EnvVault({"GCP_PROJECT_ID": "p"}), None).readiness()
        self.assertIn("GCP_PROJECT_ID", r["configured_but_unused"])


def import_script(path: Path):
    name = path.stem + secrets.token_hex(4)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # The module MUST be registered before exec_module. @dataclass resolves
    # annotations via sys.modules[cls.__module__].__dict__, so a module loaded
    # from a spec but never registered makes any dataclass in it raise
    # AttributeError: 'NoneType' object has no attribute '__dict__'.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


class StoreAdapterMockRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.binary = Path(self.temp.name) / "fixture.aab"
        self.binary.write_bytes(b"mock artifact")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_amazon_adapter_mock(self) -> None:
        module = import_script(ROOT / "scripts" / "store_amazon_deploy.py")
        env = {"AMAZON_CLIENT_ID": "mock", "AMAZON_CLIENT_SECRET": "mock", "AMAZON_APP_ID": "app", "APK_PATH": str(self.binary)}
        responses = [(200, {}, {"id": "edit"}), (200, {}, {}), (200, {"ETag": "etag"}, {}), (200, {}, {})]
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(module, "get_access_token", return_value="token"), mock.patch.object(module, "api_request", side_effect=responses):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(), 0)

    def test_huawei_adapter_mock(self) -> None:
        module = import_script(ROOT / "scripts" / "store_huawei_deploy.py")
        env = {"HUAWEI_CLIENT_ID": "mock", "HUAWEI_CLIENT_SECRET": "mock", "HUAWEI_APP_ID": "app", "AAB_PATH": str(self.binary)}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(module, "get_access_token", return_value="token"), mock.patch.object(module, "agc_get", return_value={"uploadUrl": "https://invalid", "authCode": "mock"}), mock.patch.object(module, "upload_file", return_value="mock-destination"), mock.patch.object(module, "agc_post_json", return_value={}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(), 0)

    def test_samsung_adapter_mock(self) -> None:
        module = import_script(ROOT / "scripts" / "store_samsung_deploy.py")
        env = {"SAMSUNG_SERVICE_ACCOUNT_ID": "mock", "SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY": "mock", "SAMSUNG_SELLER_ID": "seller", "SAMSUNG_APP_ID": "app", "BINARY_PATH": str(self.binary)}
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        responses = [{"createdItem": {"sessionId": "session"}}, {}, {}]
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(module, "get_access_token", return_value="token"), mock.patch.object(module, "api_post", side_effect=responses), mock.patch.object(module.urllib.request, "urlopen", return_value=response):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(), 0)

    def test_google_play_adapter_mock(self) -> None:
        module = import_script(ROOT / "scripts" / "store_google_play_deploy.py")
        env = {"ANDROID_APPLICATION_ID": "com.example.fixture", "AAB_PATH": str(self.binary), "RELEASE_TRACK": "internal", "ROLLOUT_FRACTION": ""}
        edits = mock.MagicMock()
        edits.insert.return_value.execute.return_value = {"id": "edit"}
        edits.bundles.return_value.upload.return_value.execute.return_value = {"versionCode": "1"}
        edits.tracks.return_value.update.return_value.execute.return_value = {}
        edits.commit.return_value.execute.return_value = {}
        service = mock.MagicMock()
        service.edits.return_value = edits
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(module.google.auth, "default", return_value=(object(), None)), mock.patch.object(module, "MediaFileUpload", return_value=object()), mock.patch.object(module, "build", return_value=service):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(), 0)

    def test_shell_adapters_have_fail_fast_guards(self) -> None:
        firebase = (ROOT / "scripts" / "firebase_deploy.sh").read_text(encoding="utf-8")
        appstore = (ROOT / "scripts" / "store_appstore_upload.sh").read_text(encoding="utf-8")
        for text in (firebase, appstore):
            self.assertIn("set -euo pipefail", text)
            self.assertIn("trap", text)
        self.assertNotIn("firebase-tools@latest", firebase)


if __name__ == "__main__":
    unittest.main()
