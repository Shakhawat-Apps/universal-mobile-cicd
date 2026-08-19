# Troubleshooting

## "X deployment is enabled but required secrets are not configured"

Exactly what it says — one or more of the secrets that store needs aren't set. The error names them by exact secret name. See [secrets-and-environments.md](secrets-and-environments.md) and the relevant per-store doc.

## `flutter analyze` fails CI on warnings/info you don't think should block

By default this platform runs `flutter analyze --no-fatal-warnings --no-fatal-infos` — only real errors fail the job. If your CI is failing on a warning anyway, either fix it or check whether `flutter_analyze_fatal_warnings`/`flutter_analyze_fatal_infos` got set to `true` in your `cicd.yml`.

## Android build fails with a debug-signed AAB when Google Play is enabled

This is intentional, not a bug: `require_release_signing: true` is set automatically whenever `google_play` is in `enabled_stores`, so a missing/incomplete keystore secret fails the build rather than silently shipping (or worse, trying to upload) a debug-signed AAB. Configure the four `ANDROID_KEYSTORE_*` secrets — see [android-signing.md](android-signing.md).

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
