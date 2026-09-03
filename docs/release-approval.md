# CI vs. CD, and production protection

## `deployment_mode`

| Mode | CI (analyze/test) | Build (APK/AAB/IPA) | Deploy |
|---|---|---|---|
| `ci-only` | yes | no | no |
| `build-only` | yes | yes | no |
| `deploy-only` | no | yes | yes (if allowed — see below) |
| `full` | yes | yes | yes (if allowed — see below) |

Aliases accepted (case/separator-insensitive): `CI_ONLY`→`ci-only`, `BUILD_ONLY`/`BUILD_AND_ARTIFACT`→`build-only`, `DEPLOY_ONLY`→`deploy-only`, `BUILD_AND_DEPLOY`→`full`. Use whichever spelling reads clearer in your config — they're fully equivalent, not different behaviors.

**`testing_enabled` is independent of `deployment_mode`.** Set `testing_enabled: false` to skip the analyze/format/test job in `build-only` or `full` without switching to `deploy-only` — useful when you want a build+deploy pipeline that simply doesn't run quality gates (e.g. they run elsewhere, or the app has none yet). `deploy-only` always skips testing regardless of this flag, by definition. Default is `true`.

A version tag push (`v*`) forces `deployment_mode: full` via the caller template, regardless of `cicd.yml`'s configured default — this is the "push a release tag → production release" trigger from the target release flow. An ordinary branch push never does this implicitly.

`deploy-only` still builds — there is intentionally no "redeploy a previously built artifact without rebuilding" path in this platform yet; every deploy uploads a binary this same run just produced. Use `deploy-only` to skip the analyze/test gate on a run you've already validated elsewhere, not to reuse an old build.

**Maintainer note**: `android_build`/`ios_build` depend on `ci` and check `needs.ci.result == 'success' || needs.ci.result == 'skipped'`. GitHub Actions auto-skips a job when *any* of its `needs` was itself skipped, before your `if:` is even evaluated — so without `always()` in front of that expression, `deploy-only` mode (which deliberately skips `ci`) would silently skip the build jobs too, never producing an artifact to deploy. This was a real bug found via real-run testing, now fixed with `if: always() && ...` on both build jobs. Don't remove the `always()`.

## Deploy is never allowed on a pull_request

Every deploy job's `if:` condition requires `deploy_allowed`, which `load_config.py` computes as:

```
deployment_mode in (deploy-only, full) AND github.event_name != 'pull_request'
```

This is enforced in the workflow graph itself (`mobile-pipeline.yml`'s job conditions), not by asking a caller nicely — a PR workflow run cannot reach a deploy job no matter what `deployment_mode` or `enabled_stores` say.

## Production protection

A deploy job targets the `production` GitHub Environment (configurable via `production_environment`) whenever its `release_track` looks like a full public release (`production`, `app-store`, `appstore`). Two things follow from targeting an Environment:

1. **Secret scoping** — you can put credentials only production deploys should see under that Environment's own secrets instead of the repo's general secrets.
2. **Required reviewers**, if your plan supports them — Settings → Environments → `production` → Deployment protection rules → Required reviewers. On GitHub Free, this is available for public repos but not private ones (Pro/Team/Enterprise required for private-repo environment protection). If you're on Free with a private repo, the practical substitute is: don't put `main`-push-triggered production deploys in your caller workflow — use `workflow_dispatch` for anything targeting `production`/`app-store` release tracks, so a human explicitly starts the run.

## Idempotency (reruns after a partial/prior success)

`store_google_play_deploy.py` specifically detects Google's "versionCode already published" response and reports it as a likely rerun-after-success, not a raw API error — see the script for the exact check. The other store scripts (Amazon, Samsung, Huawei) call real, edit/commit-based APIs that themselves reject a duplicate version (typically a 409/conflict-shaped response); they don't yet have the same bespoke friendly-message handling Google Play does, so a rerun there surfaces the store's own error rather than a platform-crafted one — still an accurate signal (nothing gets silently duplicated or corrupted), just less polished. In every case: a rerun re-uploads the *same build* (same versionCode/build number for that run) — it never mutates or re-publishes a *different* version under the old one's identity.

## Failure handling

No job in this platform uses `continue-on-error: true`. A failed analyze/test/build/deploy step fails the job and the run, full stop — there's no diagnostic-only step configured to swallow a real failure silently. If you ever see a job pass despite an underlying command failing, that's a bug in this platform, not intended behavior; open an issue against `universal-mobile-cicd`.
