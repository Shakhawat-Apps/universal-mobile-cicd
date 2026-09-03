# Secrets, variables, and environments

## Where secrets live

- **Repository secrets** (Settings → Secrets and variables → Actions → Secrets) — the default. Fine for a single-app repo.
- **Environment secrets** (Settings → Environments → `production` → Secrets) — scoped to jobs that declare `environment: production`. Use this for anything you only want available to a gated production deploy, not to every PR build. Deploy jobs in this platform set `environment:` automatically for production-track releases (see [release-approval.md](release-approval.md)).
- **Organization secrets** — only available if the portfolio's repos move under a GitHub Organization (they currently don't; `Shakhawat1610` is a personal account, which has no org-secrets feature). Worth doing once there are several apps sharing the same Google Play / Apple credentials, to avoid configuring the same secret N times. Until then, configure secrets per repo. See [shared-credentials-architecture.md](shared-credentials-architecture.md) for exactly which credentials can move to org level and which must always stay per-repo.

Non-sensitive values (a Workload Identity Federation provider name, a service account *email*, an app id) can go in **Variables** instead of **Secrets** — they're not credentials, and variables are visible in logs/UI which makes debugging easier. This platform accepts them as secrets too if that's simpler for you; it never treats their absence differently based on which one you used.

## Complete secret reference

| Secret | Used by | Required when |
|---|---|---|
| `ANDROID_KEYSTORE_BASE64` | Android build | `enabled_platforms` includes `android` and you want a release-signed build (required if `google_play` is enabled) |
| `ANDROID_KEYSTORE_PASSWORD` | Android build | alongside the above |
| `ANDROID_KEY_ALIAS` | Android build | alongside the above |
| `ANDROID_KEY_PASSWORD` | Android build | alongside the above |
| `IOS_DISTRIBUTION_CERTIFICATE_BASE64` | iOS build | codesigned/archive iOS build (required if `app_store` is enabled) |
| `IOS_DISTRIBUTION_CERTIFICATE_PASSWORD` | iOS build | alongside the above |
| `IOS_PROVISIONING_PROFILE_BASE64` | iOS build | alongside the above |
| `IOS_GOOGLESERVICE_INFO_PLIST_BASE64` | iOS build | only if `ios/Runner/GoogleService-Info.plist` isn't committed to the repo |
| `GOOGLE_PLAY_WIF_PROVIDER` + `GOOGLE_PLAY_WIF_SERVICE_ACCOUNT` | Google Play deploy | preferred auth path — both required together |
| `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` | Google Play deploy | fallback auth path if WIF isn't set up |
| `ASC_KEY_ID` / `ASC_ISSUER_ID` / `ASC_KEY_CONTENT_BASE64` | App Store Connect deploy | `app_store` enabled |
| `SAMSUNG_SERVICE_ACCOUNT_ID` / `SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY` / `SAMSUNG_SELLER_ID` | Samsung deploy | `samsung` enabled |
| `HUAWEI_CLIENT_ID` / `HUAWEI_CLIENT_SECRET` | Huawei deploy | `huawei` enabled |
| `AMAZON_CLIENT_ID` / `AMAZON_CLIENT_SECRET` | Amazon deploy | `amazon` enabled |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | Firebase deploy | `firebase_enabled: true` |

Every deploy job validates its required secrets as its first step and fails with the exact missing names if anything's absent — see each store's own doc for the one-time setup that produces these values. **Disabled features never require their secrets** — leaving `firebase_enabled: false` or a store out of `enabled_stores` means that job never even runs, let alone checks for credentials it doesn't need.

## Environments and production protection

This platform targets a GitHub Environment (default name `production`, configurable via `production_environment` in `cicd.yml`) for any deploy job whose `release_track` looks like a full public release (`production`, `app-store`, `appstore`). Create the environment under Settings → Environments, and add required reviewers there if your GitHub plan supports it for private repos (GitHub Pro/Team/Enterprise — environment protection rules on *private* repos are not available on the Free plan; they are available on Free for *public* repos). If your plan doesn't support required reviewers, the practical equivalent is: keep production deploys behind `workflow_dispatch` (a human has to explicitly trigger the run) rather than an automatic push trigger, and restrict who has push/write access to the repo.

## `secrets: inherit`

Your app's `.github/workflows/ci-cd.yml` must call `mobile-pipeline.yml` with `secrets: inherit` (see [templates/ci-cd.yml](../templates/ci-cd.yml)). Without it, none of your repo/environment secrets reach the nested reusable workflows and every deploy job will report them as missing even though they're configured.
