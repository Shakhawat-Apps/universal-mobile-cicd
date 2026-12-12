from __future__ import annotations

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
import tempfile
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


def import_script(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem + secrets.token_hex(4), path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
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
