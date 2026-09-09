# Secrets, variables, and environments

## Where secrets live

- **Repository secrets** (Settings → Secrets and variables → Actions → Secrets) — the default. Fine for a single-app repo.
- **Environment secrets** (Settings → Environments → `production` → Secrets) — scoped to jobs that declare `environment: production`. Use this for anything you only want available to a gated production deploy, not to every PR build. Deploy jobs in this platform set `environment:` automatically for production-track releases (see [release-approval.md](release-approval.md)).
- **Organization secrets** — available to selected repositories in `Shakhawat-Apps`. Use only for genuinely account-shareable credentials and explicitly grant each consumer repository access. Android keystores and app-specific Firebase/provisioning material remain repository-scoped. See [shared-credentials-architecture.md](shared-credentials-architecture.md).

Non-sensitive values (a Workload Identity Federation provider name, a service account *email*, an app id) can go in **Variables** instead of **Secrets** — they're not credentials, and variables are visible in logs/UI which makes debugging easier. This platform accepts them as secrets too if that's simpler for you; it never treats their absence differently based on which one you used.

## Complete secret reference

| Secret | Used by | Required when |
|---|---|---|
| `ANDROID_KEYSTORE_BASE64` | Android build | `enabled_platforms` includes `android` and `build_mode` is `release` |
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

Bootstrap readiness uses exactly five states: `READY`, `BLOCKED`, `DISABLED`,
`NOT_CONFIGURED`, and `FAILED`. Secret-name presence alone is insufficient for
Android `READY`: the local keystore, alias, and passwords must first pass a real
sign/verify probe. Invalid material is `FAILED` and returns non-zero.

## Environments and production protection

This platform targets a GitHub Environment (default name `production`, configurable via `production_environment` in `cicd.yml`) for any deploy job whose `release_track` looks like a full public release (`production`, `app-store`, `appstore`). Configure protection in repository Settings according to the current GitHub plan. If required reviewers are unavailable, keep production deploys behind `workflow_dispatch` and restrict write access.

## `secrets: inherit`

Your app's `.github/workflows/ci-cd.yml` must call `mobile-pipeline.yml` with `secrets: inherit` (see [templates/ci-cd.yml](../templates/ci-cd.yml)). Without it, none of your repo/environment secrets reach the nested reusable workflows and every deploy job will report them as missing even though they're configured.
