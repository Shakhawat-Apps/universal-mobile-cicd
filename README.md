# universal-mobile-cicd

A central, versioned, reusable GitHub Actions CI/CD platform for the Flutter
app portfolio (QuranSphere, NamazSphere, HadithSphere, DuaSphere, and any
future mobile app repo). App repos consume this platform through a tiny
caller workflow instead of maintaining their own CI/CD implementation.

```
app repo
└── .github/
    ├── cicd.yml           <- your app's settings (package id, stores, etc.)
    └── workflows/
        └── ci-cd.yml       <- thin caller pinned to mobile-pipeline.yml@v1.5.0
                ↓
      universal-mobile-cicd/.github/workflows/mobile-pipeline.yml
                ↓
      reusable-flutter-ci.yml, reusable-android.yml, reusable-ios.yml,
      reusable-firebase.yml, reusable-google-play.yml, reusable-appstore.yml,
      reusable-samsung.yml, reusable-huawei.yml, reusable-amazon.yml
```

Every stage above is independently optional and config-driven: `testing_enabled`, `enabled_platforms`, `firebase_enabled`, and `enabled_stores` each gate one job, and a disabled job never even checks for its credentials — it just doesn't run.

## Quick start

**One command** (see [docs/app-onboarding.md](docs/app-onboarding.md)):

```powershell
.\bootstrap-new-app.ps1 -AppName "DuaSphere" -SourcePath "C:\Users\USER\Desktop\DuaSphere"
```

Creates the private repo, detects your app's real Android/iOS ids,
generates `cicd.yml`/`ci-cd.yml`, provisions whatever secrets you already
have staged locally, and reports exactly what's still `NOT_CONFIGURED`.
Idempotent — safe to re-run. `-DryRun` shows the full plan without
touching anything.

**Manual equivalent** (the canonical steps remain in [docs/app-onboarding.md](docs/app-onboarding.md)):

1. Copy [templates/cicd.yml](templates/cicd.yml) to `.github/cicd.yml` in your app repo, fill in the fields that apply.
2. Copy [templates/ci-cd.yml](templates/ci-cd.yml) to `.github/workflows/ci-cd.yml`.
3. Configure whichever secrets your enabled platforms/stores need — see [docs/secrets-and-environments.md](docs/secrets-and-environments.md).
4. Push. CI runs on every push/PR; builds and deploys run according to `deployment_mode` and `enabled_stores`.

## Repository layout

| Path | Purpose |
|---|---|
| `.github/workflows/mobile-pipeline.yml` | The entrypoint apps call. Loads config, then orchestrates everything below. |
| `.github/workflows/reusable-flutter-ci.yml` | Analyze, format, unit/widget/integration tests. |
| `.github/workflows/reusable-android.yml` | APK/AAB build + signing. |
| `.github/workflows/reusable-ios.yml` | iOS build, archive/IPA + signing. |
| `.github/workflows/reusable-firebase.yml` | Optional Firestore/Storage rules, Functions, Hosting deploy. |
| `.github/workflows/reusable-{google-play,appstore,samsung,huawei,amazon}.yml` | One deploy adapter per store. |
| `actions/` | Composite actions shared across the workflows above (setup, config loading, signing, versioning, secret validation, artifact naming). |
| `scripts/` | The actual logic behind config loading, secret validation, and each store's API calls. |
| `schemas/app-cicd.schema.json` | Schema for a consumer app's `.github/cicd.yml`. |
| `templates/` | Starter files to copy into a new consumer app repo. |
| `bootstrap-new-app.ps1` | One-command onboarding — automates the "copy templates, fill in, provision secrets" steps below. |
| `toolchain-versions.json` | Canonical platform/toolchain/action/dependency pins. |
| `tests/` | Automated bootstrap, signing, security, policy, and mocked-adapter regressions. |
| `docs/` | Everything below. |

## Documentation

- [architecture.md](docs/architecture.md) — canonical components, boundaries, and readiness semantics
- [app-onboarding.md](docs/app-onboarding.md) — canonical onboarding via `bootstrap-new-app.ps1` or its manual equivalent
- [onboarding.md](docs/onboarding.md) — compatibility index pointing to canonical guidance
- [secrets-and-environments.md](docs/secrets-and-environments.md) — full secrets/variables/environments reference
- [shared-credentials-architecture.md](docs/shared-credentials-architecture.md) — the org-level credential model for multiple apps, and exactly which credentials can/can't be shared
- [android-signing.md](docs/android-signing.md)
- [ios-signing.md](docs/ios-signing.md)
- [firebase.md](docs/firebase.md) — optional backend deploy
- [google-play.md](docs/google-play.md)
- [appstore.md](docs/appstore.md)
- [samsung.md](docs/samsung.md)
- [huawei.md](docs/huawei.md)
- [amazon.md](docs/amazon.md)
- [release-approval.md](docs/release-approval.md) — CI vs CD, production protection, deployment_mode
- [versioning.md](docs/versioning.md) — immutable production pins and controlled upgrades
- [troubleshooting.md](docs/troubleshooting.md)
- [migration-quransphere.md](docs/migration-quransphere.md) — the concrete QuranSphere cutover, as a worked example

## Validating changes to this repo

Before pushing a change to any workflow/action/script:

```bash
python3 -m pip install -r requirements/validation.txt -r requirements/google-play.txt -r requirements/samsung.txt
python3 -m unittest discover -s tests -v
python3 scripts/validate_workflow_graph.py   # cross-checks every uses:/with: against the target's declared inputs
python3 scripts/security_scan.py
python3 -m py_compile scripts/*.py
bash -n scripts/*.sh
```

None of this replaces a real run — reusable-workflow bugs (reserved env var names, permission entitlement issues, `needs:`/`always()` skip semantics) routinely pass YAML/schema validation and only surface when GitHub actually resolves the call graph. See [docs/troubleshooting.md](docs/troubleshooting.md) for the specific failure modes found and fixed this way during this platform's own validation.

## Design principles this platform follows

- **CI and CD are separate.** A pull request builds and validates; it can never trigger a store deployment, regardless of configuration — this is enforced in `mobile-pipeline.yml`'s job conditions, not by convention.
- **Nothing is silently skipped.** An enabled store with missing secrets fails the job with the exact secret names it needs, rather than skipping quietly or (worse) pretending to succeed.
- **No invented credentials.** Store-adapter regressions mock network clients and are reported only as mocks; real provider validation requires separately authorized credentials and runs.
- **Signing is separated from deployment.** A build job can produce a signed artifact without ever talking to a store; a deploy job never re-derives signing, it just uploads what the build job already produced.
- **Per-app configuration, not per-app forks.** Every app's specifics (package id, bundle id, flavor, stores) live in that app's own `.github/cicd.yml`; the platform code itself stays identical across every consumer.
