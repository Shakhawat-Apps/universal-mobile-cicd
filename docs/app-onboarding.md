# One-command app onboarding

`bootstrap-new-app.ps1` (repo root) is the canonical implementation for
repo creation, config/workflow generation, secret provisioning, and
validation for a Flutter app that
already exists locally. It does not reimplement the platform: it only
wires a new app onto the same `mobile-pipeline.yml` every other app uses.

## Prerequisites (must exist before running the script)

1. A real Flutter app locally, with `pubspec.yaml` and at least one of
   `android/` or `ios/` already present (run `flutter create` first if
   the app doesn't exist yet).
2. `gh` installed and authenticated (`gh auth status`).
3. This repo (`universal-mobile-cicd`) checked out locally — the script
   reads its own `templates/` and `schemas/` rather than duplicating them.
4. Whatever store/provider credentials you already have, staged under
   `C:\Users\USER\Desktop\CI-CD-Credentials\credentials\` — see
   [shared-credentials-architecture.md](shared-credentials-architecture.md)
   and the credential source section below. Credentials are not required to
   generate and validate onboarding files. However, every Android `release`
   build requires a valid app-specific signing set and fails without it.

## One-command onboarding

```powershell
cd "path\to\universal-mobile-cicd"
.\bootstrap-new-app.ps1 -AppName "DuaSphere" -SourcePath "C:\Users\USER\Desktop\DuaSphere"
```

This does, in order:

1. **Repository** — creates `Shakhawat-Apps/DuaSphere` as private if it
   doesn't exist; if it already exists, verifies owner/visibility and
   leaves it alone. Never deletes a repo, never flips private to public.
2. **Detection** — reads `pubspec.yaml`, `android/app/build.gradle(.kts)`
   (`applicationId`), `ios/Runner.xcodeproj/project.pbxproj`
   (`PRODUCT_BUNDLE_IDENTIFIER`), the actual GitHub default branch, and
   canonical Firebase project mapping. It never invents an id; a missing id
   for an enabled source platform stops before generating config.
3. **`.github/cicd.yml`** — generated from this repo's own
   `templates/cicd.yml` shape, filled in with the detected values.
   Skipped entirely if the file already exists — an existing app's config
   is never overwritten.
4. **`.github/workflows/ci-cd.yml`** — generated from
   `templates/ci-cd.yml`, pinned to the immutable
   `Shakhawat-Apps/universal-mobile-cicd@v1.5.0` release.
   Its push trigger is set to the repository's reported default branch
   (`main`, `master`, or a custom branch). An existing caller is preserved,
   but a wrong branch/reusable-workflow target is a hard validation failure.
5. **Mandatory validation** — checks the config schema and the caller's YAML,
   reusable-workflow target, inherited secrets, and default-branch trigger.
   Invalid existing or generated files stop non-zero before secret upload,
   commit, or push. `-Validate:$false` cannot bypass these safety gates.
6. **Secret provisioning** — see below.
7. **Git wiring** — `git init`/`remote add` if needed, then a commit
   containing *only* the two generated files (never any of the app's own
   source). A brand-new repo gets this pushed straight to its default
   branch; a repo that already had commits gets it pushed to a
   `cicd-onboarding` branch instead, with a `gh pr create` command printed
   — the local default branch is never touched in that case.
8. **Provider readiness matrix** — printed and included in the JSON report.

Then, as your own next step (this script deliberately does not do it for
you): commit and push your actual app source. A repo with only the two
CI/CD files has nothing for `flutter pub get`/`flutter build` to build —
that's expected, not a bug.

## Dry run

```powershell
.\bootstrap-new-app.ps1 -AppName "DuaSphere" -SourcePath "C:\Users\USER\Desktop\DuaSphere" -DryRun
```

Prints the exact same plan — repo action, detected values, files that
would be written, secrets that would be uploaded, provider matrix — using
`[would]` lines instead of doing any of it. Creates nothing, writes
nothing, uploads nothing, pushes nothing.

## Triggering a real validation run

```powershell
.\bootstrap-new-app.ps1 -AppName "DuaSphere" -SourcePath "C:\Users\USER\Desktop\DuaSphere" -TriggerValidation
```

Only useful once your app's actual source has been pushed (see above) —
dispatches `ci-cd.yml` on the new repo and polls a real run to completion,
printing the run id and conclusion. Off by default because it's slow and
meaningless before real source exists in the repo.

## Idempotency

Running the same command twice is safe:

- an existing repo is detected and left alone (ownership/visibility never
  changed)
- every configured `origin` fetch/push URL must resolve to the requested
  GitHub owner/repository; a mismatch stops before any mutation or push
- an existing `cicd.yml`/`ci-cd.yml` is left alone
- a secret already set on the repo is **never re-uploaded or rotated** —
  the script checks `gh secret list` first and skips anything already
  present
- no duplicate commits, branches, or PRs are created — a second run with
  nothing new to do reports `git_action: no-op`

This was verified for real (not just read from the code): running the
script twice against the same throwaway test repo produced zero new
commits, zero secret uploads, and identical output data on both
`android_signing` matrix entries.

## Credential source (never a repo-to-repo read-back)

GitHub does not let you read a secret's value back once set, so per-app
provisioning can only ever come from a **local file**, never from another
repo's existing secret. This reuses the exact same
`credentials\shared\` (account-shareable) and `credentials\<app>\`
(per-app) layout, and the same canonical file names, as the existing
`C:\Users\USER\Desktop\CI-CD-Credentials\bootstrap.ps1` tool — see that
tool's `README.md` for the full file list. `-CredentialStorePath` lets you
point at a different root if needed; the default is that same folder.

### Classification

| Class | Meaning | Examples |
|---|---|---|
| A — app-specific | Never reusable across apps | `ANDROID_KEYSTORE_*`, `IOS_PROVISIONING_PROFILE_BASE64`, `FIREBASE_SERVICE_ACCOUNT_JSON` |
| B — account-shareable | One provider account, many apps | `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON`, `ASC_*`, `IOS_DISTRIBUTION_CERTIFICATE_*`, `SAMSUNG_*`, `HUAWEI_*`, `AMAZON_*` |
| C — environment-specific | Not modeled as a distinct secret today — `target_environment` is derived from `deployment_mode`, not a credential | — |
| D — non-secret config | Lives in `cicd.yml`, never uploaded as a secret | `android_application_id`, `ios_bundle_id`, `firebase_project_id`, `samsung_app_id`, `huawei_app_id`, `amazon_app_id` |

Every upload happens via `gh secret set` from a local temp file (base64
where the platform expects base64), value never printed, temp file
deleted immediately after. Verification after upload only ever checks
`gh secret list` — names and timestamps, never values.

**Org-level (class B) sharing across apps** needs both apps' repos inside
`Shakhawat-Apps` and the CLI token to carry `admin:org` — see
[shared-credentials-architecture.md](shared-credentials-architecture.md)
for the current state of both. Until then, class-B secrets upload as
repo-scoped secrets on the new app, same as today's QuranSphere.

## Google Play: internal / closed / production

`cicd.yml`'s `release_track` field is exactly what `reusable-google-play.yml`
passes as `RELEASE_TRACK` to the Play Developer API — `internal`, `alpha`
(closed), `beta` (closed), `production`, or any custom track name your
account has configured. Nothing in this platform hardcodes a testing
requirement or forces production — you choose the track per app, per
release, including via `workflow_dispatch`'s `release_track` override.
`google_play_rollout_fraction` additionally supports a staged rollout on
`production`. The adapter (`scripts/store_google_play_deploy.py`) already
handles the idempotent-rerun case (a versionCode already published comes
back as a clear message, not a generic error) — nothing about onboarding
changes that.

## Apple / App Store Connect

A personal Apple Developer account works the same as an organization
one for API-key-based automation — `reusable-appstore.yml` already
distinguishes `codesign: false` (fast, no-signing CI builds, no secrets
needed) from `codesign: true` (full archive + IPA, requires the real
signing secrets). Missing Apple secrets show as `apple: NOT_CONFIGURED`
in the matrix; Android CI/build keeps working regardless.

## Other providers

Firebase backend deployment is enabled only when both `firebase.json` and a
valid `.firebaserc` `projects.default` mapping exist. Mobile client files
(`google-services.json` / `GoogleService-Info.plist`) never enable backend
deployment on their own. If present, their project ids must agree with the
canonical mapping; a mismatch is a hard failure. A staged Firebase service
account is also checked against that project before upload.

Firebase, Samsung, Huawei, and Amazon use the same readiness vocabulary:
`DISABLED` when the capability is off, `NOT_CONFIGURED` when it is enabled
but no required secret is present, `BLOCKED` for partial/staged-but-unavailable
state, and `READY` only when the validated config enables it and every required
secret name is verifiably present on the repository.

## Troubleshooting

- **`flutter pub get` fails with "Expected to find project root"** — the
  repo has the two `.github` files but not your actual app source yet.
  Commit and push the rest of your app (the script deliberately never
  does this for you).
- **A store shows `BLOCKED` instead of `READY`/`NOT_CONFIGURED`** — some
  but not all of that provider's secrets are set; check the matrix's
  per-secret detail for which one is missing.
- **Reusable workflow calls fail with "workflow was not found"** — check
  `Shakhawat-Apps/universal-mobile-cicd`'s own
  `actions/permissions/access` is `organization` (one-time, central-repo
  setting, not per-app — the bootstrap script checks and warns but never
  changes it automatically).
- **Existing `cicd.yml`/`ci-cd.yml` wasn't updated** — intentional; the
  script never overwrites an existing onboarding file. Edit it by hand.

## Security model

- Credential files live outside every git repo and are never committed
  (see the existing `CI-CD-Credentials` tool's own `.gitignore`-equivalent
  discipline: the folder isn't inside any repo at all).
- No secret value is ever printed, logged, or echoed by this script —
  only file presence, format validity (JSON parses / PEM header / non-
  empty), and post-upload secret *names*.
- No secret is ever read back from GitHub — provisioning is strictly
  local-file → `gh secret set`, one direction only.
- Android signing material is always app-specific and this script never
  copies one app's keystore into another app's secrets.
- A missing/blocked store never disables unrelated analysis/tests. Android
  release builds still require valid Android signing; store credentials do not.

## What's still genuinely manual

Creating each provider's developer/seller account, generating their
API key/certificate/service-account through their own console, and (for
Google Play/Apple) the one-time per-app grant of that credential to the
new app's listing — no script can do this on your behalf. Full
click-paths live in
`C:\Users\USER\Desktop\CI-CD-Credentials\MANUAL-CHECKLIST.md`.

## Onboarding the next app after this one

```powershell
.\bootstrap-new-app.ps1 -AppName "HadithSphere" -SourcePath "C:\Users\USER\Desktop\HadithSphere"
```

Same command, same script, no per-app code changes anywhere in this
platform repo.
