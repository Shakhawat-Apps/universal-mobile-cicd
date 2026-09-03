# Shared credential architecture for the portfolio

Where this stands today, and the exact structure required before QuranSphere,
NamazSphere, HadithSphere, DuaSphere, and future apps can share store
credentials instead of each repo configuring its own copy.

## Current state (verified against the live account)

- `Shakhawat1610` is a **personal GitHub account**, not an organization (`gh api users/Shakhawat1610` → `"type": "User"`).
- Personal accounts have **no org-level secrets feature at all** — every secret must live on the individual repo (or that repo's Environments).
- Today, only QuranSphere exists as a real consumer, with only its own Android keystore secrets configured. There is nothing to share yet, so this has caused no actual duplication so far — but it will the moment a second app needs the same Google Play/Apple/Samsung/Huawei/Amazon account.

**This platform does not require an organization to function.** `secrets: inherit` + per-repo secrets works today and will keep working. An organization is only what turns "configure the same credential N times" into "configure it once." No organization has been created — that action needs your explicit approval, per your instruction, and isn't something to do silently as a side effect of a CI/CD task.

## Which credentials are genuinely shareable across apps, and which aren't

Not everything can move to org level — it depends on what the credential is actually scoped to on the provider's side:

| Credential | Scope on the provider's side | Shareable across apps? |
|---|---|---|
| `ANDROID_KEYSTORE_*` | One upload key per app (each app has its own Play Store listing/identity) | **No — stays per-repo.** Sharing a signing key across unrelated apps is a security anti-pattern, not just a config inconvenience. |
| `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` / `GOOGLE_PLAY_WIF_*` | A Play Console service account is granted access **per app** in Play Console's own UI, but one account/key can hold grants to many apps | **Yes**, if one Play Console developer account publishes all the apps — the same key just needs a per-app access grant added in Play Console each time a new app onboards (a one-time manual step per app, not per deploy). |
| `ASC_KEY_ID` / `ASC_ISSUER_ID` / `ASC_KEY_CONTENT_BASE64` | App Store Connect API keys are issued **per Apple Developer Team**, not per app | **Yes**, if all apps are under the same Apple Developer Team. |
| `IOS_DISTRIBUTION_CERTIFICATE_*` | A distribution certificate is also issued per Team, reusable to sign any app under it | **Yes**, same condition as above. |
| `IOS_PROVISIONING_PROFILE_BASE64` | A provisioning profile is tied to **one specific bundle id** | **No — stays per-repo**, even when the certificate above is shared. |
| `SAMSUNG_SERVICE_ACCOUNT_*` / `SAMSUNG_SELLER_ID` | One Seller Portal account can manage many apps | **Yes.** |
| `HUAWEI_CLIENT_ID` / `HUAWEI_CLIENT_SECRET` | One AppGallery Connect API client can manage many apps | **Yes.** |
| `AMAZON_CLIENT_ID` / `AMAZON_CLIENT_SECRET` | One Amazon LWA security profile can manage many apps | **Yes.** |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | A service account key is scoped to **one GCP/Firebase project**, and each app in this portfolio has (or will have) its own separate Firebase project | **No, by default — stays per-repo.** A single service account *can* be granted cross-project IAM access in GCP, but that widens blast radius (a compromised key for one app's CI could touch every app's Firebase project) for a convenience that doesn't save much — there's no per-deploy manual step being repeated, just one secret per repo, once. Not recommended. |

Per-app identifiers (`android_application_id`, `ios_bundle_id`, `samsung_app_id`, `huawei_app_id`, `amazon_app_id`, `firebase_project_id`) are **never** secrets regardless of the above — they already live in each app's own `cicd.yml`, in plain text, by design (see `schemas/app-cicd.schema.json`). Nothing in this document changes that.

## The target architecture, once an organization exists

```
GitHub Organization (does not exist yet — requires your explicit approval to create)
  │
  ├─ Organization secrets (visibility: selected repositories = QuranSphere, NamazSphere, ...)
  │    GOOGLE_PLAY_WIF_PROVIDER / GOOGLE_PLAY_WIF_SERVICE_ACCOUNT   (or GOOGLE_PLAY_SERVICE_ACCOUNT_JSON)
  │    ASC_KEY_ID / ASC_ISSUER_ID / ASC_KEY_CONTENT_BASE64
  │    IOS_DISTRIBUTION_CERTIFICATE_BASE64 / IOS_DISTRIBUTION_CERTIFICATE_PASSWORD
  │    SAMSUNG_SERVICE_ACCOUNT_ID / SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY / SAMSUNG_SELLER_ID
  │    HUAWEI_CLIENT_ID / HUAWEI_CLIENT_SECRET
  │    AMAZON_CLIENT_ID / AMAZON_CLIENT_SECRET
  │
  ├─ universal-mobile-cicd   (moves into the org, or stays personal and is simply referenced by org repos — either works, GitHub reusable workflows don't require same-owner)
  │
  └─ Per-repo secrets (stay exactly where they are — never move to org level)
       QuranSphere:    ANDROID_KEYSTORE_*, IOS_PROVISIONING_PROFILE_BASE64, FIREBASE_SERVICE_ACCOUNT_JSON
       NamazSphere:     ANDROID_KEYSTORE_*, IOS_PROVISIONING_PROFILE_BASE64, FIREBASE_SERVICE_ACCOUNT_JSON
       (future apps):   same shape
```

Nothing in `mobile-pipeline.yml` or any reusable workflow needs to change for this — `secrets: inherit` already pulls from whichever scope GitHub resolves the secret at (repo, environment, or org), transparently. The migration from "every app configures its own Play/Apple/Samsung/Huawei/Amazon credentials" to "configure once at org level" is a **GitHub Settings change, not a code change**.

## Exact steps, when you're ready (none of this has been done)

1. Create the GitHub organization (or convert this account — GitHub supports converting a user account to an org, which preserves repos; either path works). **Requires your explicit action** — not done here.
2. Move (or re-create) `universal-mobile-cicd` and the app repos under it, if you want them there — optional; cross-owner reusable workflow references work fine too.
3. Settings → Secrets and variables → Actions → Organization secrets → add each shareable credential once, with visibility scoped to "Selected repositories" (QuranSphere + future apps) rather than "All repositories" — least privilege, matching what this platform already does with `permissions: contents: read` everywhere.
4. Per-app secrets (`ANDROID_KEYSTORE_*`, `IOS_PROVISIONING_PROFILE_BASE64`, `FIREBASE_SERVICE_ACCOUNT_JSON`) stay configured per-repo exactly as QuranSphere's already are — no change.
5. For Google Play/Apple specifically: grant the shared service account / API key access to each new app in Play Console / App Store Connect's own UI as that app onboards — a one-time, per-app, human action, not something CI can do (see `docs/onboarding.md`'s one-time-manual-tasks list).
