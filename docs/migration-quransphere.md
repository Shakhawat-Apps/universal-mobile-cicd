# Migration case study: QuranSphere

> Historical evidence only. This records the original migration and its then-current
> refs; it is not canonical setup guidance and must not be used instead of
> [architecture.md](architecture.md), [app-onboarding.md](app-onboarding.md), or
> [versioning.md](versioning.md). Phase 3 did not modify QuranSphere application code.

A worked example of moving a real app off ad hoc CI/CD onto this platform,
including the actual bugs found and fixed along the way. Useful as a
template for any future app that has existing hand-rolled workflows to
retire.

## Starting state (found by inspection, not assumed)

- GitHub's configured default branch (`main`) was a near-empty placeholder — all real app history lived on `stabilization/2026-07-09` instead.
- `stabilization/2026-07-09` had 170+ uncommitted, in-progress file changes at the time of migration — active developer work that had to be left completely untouched.
- Tracked CI/CD files: `.github/workflow-archive/{android-release,build,ci,ios-release}.yml` (dead) and `.github/workflows/{build.yml, master-ci-cd.yml}` (the latter was the live-but-failing pipeline).
- Several **untracked, never-committed** local scratch files existed in the working copy (`master-cicd.yml`, `quransphere-master-ci-cd.yml`, assorted `workflows-backup*/` directories) — these were left physically untouched since they were never part of the repo's history.
- `master-ci-cd.yml` had been failing consistently. Root cause: `flutter analyze` was run with no `--no-fatal-warnings`/`--no-fatal-infos`, so 8 pre-existing info/warning-level issues (not errors) failed the whole job.
- Android signing secrets (`ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`, `ANDROID_KEY_PASSWORD`) were already configured and valid. No Google Play/Apple/Samsung/Huawei/Amazon credentials existed.

## What changed

Isolated in a separate git worktree checked out from clean `origin/stabilization/2026-07-09` (never touching the working copy with the 170+ uncommitted files), on branch `ci/universal-mobile-cicd-migration`:

- Removed (git rm, tracked files only): `.github/workflow-archive/*` (4 files), `.github/workflows/build.yml`, `.github/workflows/master-ci-cd.yml`.
- Added `.github/cicd.yml` — `enabled_stores: []`, `deployment_mode: build-only` (CI + signed builds, no deployment attempted anywhere yet).
- Added `.github/workflows/ci-cd.yml` — the ~10-line caller, pinned to `universal-mobile-cicd@v1`.
- Added a clean `.github/CICD_SECRETS.md` documenting exactly what's configured vs. still needed per store.
- PR [#1](https://github.com/Shakhawat1610/QuranSphere/pull/1) opened against `stabilization/2026-07-09` (not `main` — see above). Left unmerged deliberately; the base branch already carries a large uncommitted stack the user is mid-way through.

## Bugs found and fixed during real-run validation

None of these were caught by local YAML parsing — all were found by pushing to `universal-mobile-cicd@main`, dispatching the pipeline against the real QuranSphere repo, and bisecting `startup_failure` results against actual GitHub Actions runs until each root cause was isolated:

1. **Reserved environment variable name.** `actions/load-config` set `env: GITHUB_EVENT_NAME: ${{ github.event_name }}` — `GITHUB_*`-prefixed env var names are reserved by the runner and cannot be set by a workflow. Fixed by removing the redundant assignment (the runner already provides it ambiently).
2. **`environment:` resolving to `null`.** Deploy workflows used `environment: ${{ inputs.target_environment || null }}` intending "no environment for non-production tracks." This is not reliably valid. Fixed by always resolving `target_environment` to a real, non-empty name (`"non-production"` when not a production release).
3. **`id-token: write` permission breaks the whole run on this account.** Declaring `permissions: id-token: write` *anywhere* in the call graph — even in `reusable-google-play.yml` alone, unreached by the run's actual `if:` conditions — made the entire triggering run fail at `startup_failure` before any job started. This was the hardest bug to isolate (many rounds of bisection, including ruling out stale-cache and rate-limit theories) and appears to be an OIDC/id-token entitlement restriction on this specific GitHub account/plan rather than a syntax bug. Fixed by not declaring `id-token: write` anywhere by default; Google Play's Workload Identity Federation path now requires an explicit opt-in edit — see [google-play.md](google-play.md).

## Confirmed working, on real runs against real QuranSphere code

- The full 8-job graph resolves and executes correctly at both `@main` (during debugging) and the final `@v1` tag.
- `flutter analyze`/`flutter test` genuinely ran and failed on a **real** issue: 60 files in the checked-in code aren't `dart format`-clean. This is left for the user to fix — it's application code, out of scope for a CI/CD migration, and the new pipeline correctly refuses to treat it as passing.
- Because CI failed, `android_build`/`ios_build` correctly show as `skipped`, and all 5 store-deploy jobs correctly show as `skipped` in turn — the dependency chain works as designed.
- Confirmed on an actual `pull_request`-triggered run (not just `workflow_dispatch`): every deploy job appears in the job list and is `skipped`, never attempted — the pull_request guard is real, not just a good intention in the docs.
- Android signing secrets are wired correctly (verified by code path; a fully green Android build additionally requires the `dart format` issue to be resolved first, since `ci` gates `android_build`).

## Remaining for the user

- Merge PR #1 into `stabilization/2026-07-09` when ready (not done automatically).
- Fix the 60 `dart format`-dirty files (`dart format lib`) so CI goes green — not attempted here since it touches application source broadly and the branch already has 170+ files of unrelated in-progress work.
- Decide on `main` vs. `stabilization/2026-07-09` as the real trunk going forward; `ci-cd.yml` currently triggers on both.
- Delete the stray, unused `KEYALIAS` secret if desired (harmless either way — the pipeline never reads it).
- Add required-reviewer protection to the `production` GitHub Environment (created bare, no protection rules, during this migration) if the GitHub plan supports it for private repos.
