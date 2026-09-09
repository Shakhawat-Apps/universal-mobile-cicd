# Troubleshooting

## A run fails instantly with `startup_failure` and zero jobs listed

This means GitHub couldn't resolve the workflow-call graph at all — it's not your app code. Causes confirmed during this platform's own validation against a real repo (root-caused by bisecting real Actions runs, each one below cost real debugging time so they're recorded precisely):

- **A `permissions: id-token: write` block anywhere in the call graph**, even scoped to a single nested reusable workflow that isn't on the execution path for this run. On some GitHub accounts/plans, requesting this permission at all makes the *entire* run fail at startup rather than degrading gracefully. This is why `reusable-google-play.yml` does not declare `id-token: write` by default — see [google-play.md](google-play.md).
- **Setting an environment variable named `GITHUB_*` or `RUNNER_*`** in any step's `env:` block (e.g. `GITHUB_EVENT_NAME`). These names are reserved by the runner; GitHub already provides them ambiently, so you never need to set them yourself.
- **An `environment:` job key that can resolve to an empty string or `null`** (e.g. `environment: ${{ inputs.x || null }}` where `inputs.x` is empty). Always resolve `environment:` to a real, non-empty name — this platform's reusable deploy workflows default `target_environment` to `"non-production"` rather than empty for exactly this reason.

If you hit a `startup_failure` with none of the above present, bisect: strip the workflow down to the smallest job graph that still fails, using `gh workflow run` + `gh run view --json status,conclusion` in a loop, changing one thing at a time. `gh workflow run`'s response is sometimes a synchronous 422 with a genuinely useful message (as it was for the `GITHUB_EVENT_NAME` case above) — check that first before resorting to bisection.

## A job silently never runs — no failure, it just shows `skipped` when you expected it to run

Check whether that job's `needs:` list includes a job that was itself `skipped` (not failed). GitHub Actions auto-skips a job whenever *any* job in its `needs:` was skipped, **before your job's own `if:` condition is even evaluated** — a custom `if:` does not override this by itself. This bit `android_build`/`ios_build` in `mobile-pipeline.yml`: they `needs: [config, ci]` and are supposed to run whenever `ci` succeeded *or was deliberately skipped* (`deploy-only` mode skips `ci` on purpose), but without `always()` in the `if:`, GitHub skipped them the instant it saw `ci` was skipped, regardless of what the condition actually checked. Fix: put `always() && ...` at the front of the `if:` expression, then let the rest of the expression do the real gating (see the comments on those two jobs in `mobile-pipeline.yml`). Only add `always()` where you actually want to survive a skipped/failed dependency — don't add it reflexively, since it also means a job with `always()` will attempt to run even after a dependency *failed*, unless your explicit condition checks for that too (as this platform's `android_build`/`ios_build` do).

## GitHub-hosted runner build fails with "No space left on device"

Seen for real during validation on a large Flutter app (QuranSphere) — `ubuntu-latest` runners ship with ~14GB free, which Gradle/R8 release-bundle packaging for an app with substantial bundled assets can exceed. `reusable-android.yml` now reclaims space (unused dotnet/Haskell toolchains, Android emulator system images, PowerShell, Chromium, dangling Docker images — none of which a Flutter/Gradle build touches) as its first real step. If you still hit this on an even larger app, the same step is the place to extend — GitHub-hosted runners can't be given more disk, so the only lever is freeing what's already there or moving to a self-hosted/larger runner.

## "X deployment is enabled but required secrets are not configured"

Exactly what it says — one or more of the secrets that store needs aren't set. The error names them by exact secret name. See [secrets-and-environments.md](secrets-and-environments.md) and the relevant per-store doc.

## `flutter analyze` fails CI on warnings/info you don't think should block

By default this platform runs `flutter analyze --no-fatal-warnings --no-fatal-infos` — only real errors fail the job. If your CI is failing on a warning anyway, either fix it or check whether `flutter_analyze_fatal_warnings`/`flutter_analyze_fatal_infos` got set to `true` in your `cicd.yml`.

## Android build fails with a debug-signed AAB when Google Play is enabled

Every `build_mode: release` Android build now requires the four
`ANDROID_KEYSTORE_*` credentials and cryptographically verifies the produced
AAB before upload. A Google Play-capable build additionally refuses any
non-release `build_mode`. Configure the four canonical secrets and make sure
the app's release build type uses its release signing config rather than
`signingConfigs.debug`; see [android-signing.md](android-signing.md).

## iOS build fails with "requires codesigning... but ... are not fully configured"

Same shape of intentional failure for `app_store`. See [ios-signing.md](ios-signing.md).

## A store job didn't run at all — not even a failed/skipped entry

Check `enabled_stores` in `.github/cicd.yml`. A store not listed there gets no job — this is different from a store that's listed but misconfigured (which fails loudly instead). If you expected a job and don't see one in the Actions run's job list, the store almost certainly isn't in `enabled_stores`, or `enabled_platforms` doesn't include the platform that store needs (e.g. `google_play` needs `android`).

## Deploy job ran on a pull_request when it shouldn't have

This platform prevents this at the workflow-graph level (see [release-approval.md](release-approval.md)) — if you're seeing it happen, first confirm you're actually calling `mobile-pipeline.yml@v1` from this repo and not a modified copy, then open an issue; this would be a real bug.

## "No .aab/.apk/.ipa file found in downloaded artifact"

The build job ran but didn't produce what the deploy job expected — usually means `build_apk: true` is missing from `cicd.yml` (Amazon requires this) or the artifact name computed by `android-build`/`ios-build` doesn't match what got passed to the deploy job. Check the build job's "Resolve *** artifact name" step output against the deploy job's "Download *** artifact" step input.

## Google Play: "Failed to resolve Google credentials via google.auth.default()"

Neither Workload Identity Federation nor the JSON key fallback is fully configured. See [google-play.md](google-play.md) — you need either both `GOOGLE_PLAY_WIF_PROVIDER` and `GOOGLE_PLAY_WIF_SERVICE_ACCOUNT`, or `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON`.

## GitHub Actions run doesn't show the job you expect at all

Reusable-workflow job graphs are resolved from the YAML at trigger time. If you just edited `.github/cicd.yml` or `ci-cd.yml`, make sure the run you're looking at is *after* that commit — GitHub evaluates the workflow file as of the commit that triggered the run, not the latest on the branch.
