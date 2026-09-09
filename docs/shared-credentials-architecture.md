# Shared credential architecture

This document defines credential scope. Live repository membership, visibility,
plan features, and configured secret names must be queried when onboarding; they
must not be copied from an old snapshot in documentation.

## Scope rules

| Credential | Scope | Sharing policy |
|---|---|---|
| `ANDROID_KEYSTORE_*` | One app signing identity | Repository only; never share across unrelated apps |
| `IOS_PROVISIONING_PROFILE_BASE64` | One bundle identifier | Repository only |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | One Firebase/GCP project | Repository only by default |
| `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` / `GOOGLE_PLAY_WIF_*` | Publisher account with per-app grants | Organization secret only after each app grant is confirmed |
| `ASC_KEY_*`, `ASC_ISSUER_ID` | Apple Developer team | Organization secret when apps share the team |
| `IOS_DISTRIBUTION_CERTIFICATE_*` | Apple Developer team | Organization secret when apps share the team |
| `SAMSUNG_*`, `HUAWEI_*`, `AMAZON_*` | Seller/publisher account | Organization secret when apps share that account |

Non-secret app identifiers stay in `.github/cicd.yml`; they are never stored as
credentials. An organization secret must be restricted to selected consumer
repositories. `secrets: inherit` lets a reusable workflow receive the effective
repository/environment/organization value without changing its canonical name.

## Safety rules

- Bootstrap never reads secret values back from GitHub. It only inventories names.
- Existing secret names are skipped and never rotated automatically.
- App-specific signing material is never copied from another app.
- Credential staging directories remain outside app repositories and are protected
  by the platform `.gitignore` patterns when testing locally.
- A missing or partial set is `NOT_CONFIGURED`/`BLOCKED`; invalid material is
  `FAILED`; only a usable validated set is `READY`.

See [secrets-and-environments.md](secrets-and-environments.md) for names and
[app-onboarding.md](app-onboarding.md) for provisioning behavior.
