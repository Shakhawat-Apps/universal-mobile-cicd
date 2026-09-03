# Shared credential architecture for the portfolio

Where this stands today, and the exact structure required before QuranSphere,
NamazSphere, HadithSphere, DuaSphere, and future apps can share store
credentials instead of each repo configuring its own copy.

## Current state (verified against the live account, 2026-09-03)

- The organization `Shakhawat-Apps` exists and `Shakhawat1610` is its admin (`gh api user/orgs` → `Shakhawat-Apps`).
- **`universal-mobile-cicd` has been transferred into `Shakhawat-Apps`** (`gh api repos/Shakhawat1610/universal-mobile-cicd/transfer -X POST -f new_owner=Shakhawat-Apps`, confirmed). It now lives at `https://github.com/Shakhawat-Apps/universal-mobile-cicd`; the old `Shakhawat1610/universal-mobile-cicd` URL 302-redirects there. Its `actions/permissions/access` is set to `organization`.
- **`universal-mobile-cicd` is now public**, not private (`gh api --method PATCH repos/Shakhawat-Apps/universal-mobile-cicd -f private=false`, confirmed `"visibility": "public"`). This was required, not cosmetic — see the platform-limitation note below.
- **`QuranSphere` was deliberately NOT transferred** and stays a personal repo under `Shakhawat1610`. This was the user's explicit choice among the transfer options presented (transfer only the platform repo, not the app repo).
- **Real, tested platform limitation this transfer exposed**: setting a private org repo's Actions access to `organization` does **not** extend to a repo outside that org. With `universal-mobile-cicd` private and QuranSphere personal, `gh workflow run` against QuranSphere failed to resolve `mobile-pipeline.yml` at all — confirmed by testing, not assumed. GitHub's per-repo Actions-access setting (`none`/`user`/`organization`/`enterprise`) has no "grant this specific outside repo access" option; it only scopes within the owner's own account/org boundary. Making the platform repo **public** is what actually fixed cross-owner resolution — reusable workflows in a public repo are callable by any repo regardless of org membership. Re-verified via a real `gh workflow run` after going public: the full 11-job graph now resolves (run `33800057173`, 2026-09-03).
- **Practical consequence for org-level secrets**: because QuranSphere (the only real consumer today) is NOT a member of `Shakhawat-Apps`, an org-level secret scoped to "selected repositories" in `Shakhawat-Apps` cannot be selected for QuranSphere at all — the org's secret-visibility picker only lists repos that belong to the org. So org-level secret sharing is not yet *usable*, even though the org and the platform repo are now in place. It becomes usable the moment a second consumer app repo is itself transferred into `Shakhawat-Apps` (see Exact steps, below) — `universal-mobile-cicd` moving alone doesn't unlock it, since the platform repo itself never holds or needs store credentials.
- The authenticated CLI session's token has scopes `gist, read:org, repo, workflow` — no `admin:org`. This is enough to read org membership/repo lists and (as demonstrated) transfer a repo and flip its own Actions-access/visibility settings, but not enough to manage the org's Actions permissions for *other* member repos or create org-level secrets. Run `gh auth refresh -h github.com -s admin:org` (interactive, needs browser approval) before attempting org-secret management via `gh`.
- Today, only QuranSphere exists as a real consumer, with only its own Android keystore secrets configured. There is nothing to share yet, so this has caused no actual duplication so far — but it will the moment a second app needs the same Google Play/Apple/Samsung/Huawei/Amazon account, and at that point transferring that second app's repo (not just the platform) is what actually enables org-secret sharing.

**This platform does not require an organization to function.** `secrets: inherit` + per-repo secrets works today and will keep working — that's exactly QuranSphere's current mode. Transferring *app* repos into `Shakhawat-Apps` is what turns "configure the same credential N times" into "configure it once." See `C:\Users\USER\Desktop\CI-CD-Credentials\MANUAL-CHECKLIST.md` (local, not in this repo) for the exact transfer steps for the next app.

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

## The target architecture, once app repos are transferred into the existing organization

```
GitHub Organization Shakhawat-Apps (exists today; owns universal-mobile-cicd, public, 1 repo)
  │
  ├─ Organization secrets (visibility: selected repositories = QuranSphere, NamazSphere, ...)
  │    — not usable yet: the picker can only select repos that are already
  │      members of the org, and no app repo has been transferred yet.
  │    GOOGLE_PLAY_WIF_PROVIDER / GOOGLE_PLAY_WIF_SERVICE_ACCOUNT   (or GOOGLE_PLAY_SERVICE_ACCOUNT_JSON)
  │    ASC_KEY_ID / ASC_ISSUER_ID / ASC_KEY_CONTENT_BASE64
  │    IOS_DISTRIBUTION_CERTIFICATE_BASE64 / IOS_DISTRIBUTION_CERTIFICATE_PASSWORD
  │    SAMSUNG_SERVICE_ACCOUNT_ID / SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY / SAMSUNG_SELLER_ID
  │    HUAWEI_CLIENT_ID / HUAWEI_CLIENT_SECRET
  │    AMAZON_CLIENT_ID / AMAZON_CLIENT_SECRET
  │
  ├─ universal-mobile-cicd   (transferred + public — done. Public was required for
  │                           cross-owner reusable-workflow resolution, not just
  │                           org-secret sharing; see Current state above.)
  │
  └─ Per-repo secrets (stay exactly where they are — never move to org level)
       QuranSphere (still personal, Shakhawat1610):
                        ANDROID_KEYSTORE_*, IOS_PROVISIONING_PROFILE_BASE64, FIREBASE_SERVICE_ACCOUNT_JSON
       NamazSphere:     ANDROID_KEYSTORE_*, IOS_PROVISIONING_PROFILE_BASE64, FIREBASE_SERVICE_ACCOUNT_JSON
       (future apps):   same shape
```

Nothing in `mobile-pipeline.yml` or any reusable workflow needs to change for this — `secrets: inherit` already pulls from whichever scope GitHub resolves the secret at (repo, environment, or org), transparently. The migration from "every app configures its own Play/Apple/Samsung/Huawei/Amazon credentials" to "configure once at org level" is a **GitHub Settings change, not a code change** — but it requires the *app* repo, not just the platform repo, to be an org member.

## Exact steps, when you're ready to actually share a credential across apps

`universal-mobile-cicd`'s transfer + public visibility (steps below marked done) only fixed cross-owner workflow resolution. It does **not** by itself enable org-level secret sharing — that needs at least two app repos inside the org.

1. ~~Transfer `universal-mobile-cicd` into `Shakhawat-Apps`.~~ **Done.**
2. ~~Make `universal-mobile-cicd` public (required for QuranSphere, outside the org, to resolve its reusable workflows).~~ **Done.**
3. When a second app (e.g. NamazSphere) is ready to onboard and shares a store account with QuranSphere: transfer **both** app repos into `Shakhawat-Apps` — Settings → General → Danger Zone → Transfer ownership, per repo. **Requires your explicit action**; changes clone URLs (GitHub redirects the old ones, but update anything hardcoded — e.g. any local `git remote` URLs, same as was done for `universal-mobile-cicd` this session).
4. `gh auth refresh -h github.com -s admin:org` in an interactive terminal (browser approval) so `gh secret set --org` works — the token used by automated sessions doesn't carry this scope.
5. Settings (org level) → Secrets and variables → Actions → Organization secrets → add each shareable credential once, with visibility scoped to "Selected repositories" (the transferred app repos) rather than "All repositories" — least privilege, matching what this platform already does with `permissions: contents: read` everywhere. `C:\Users\USER\Desktop\CI-CD-Credentials\bootstrap.ps1 -Action Upload -Scope Org` does this from the CLI once steps 3–4 are done.
6. Per-app secrets (`ANDROID_KEYSTORE_*`, `IOS_PROVISIONING_PROFILE_BASE64`, `FIREBASE_SERVICE_ACCOUNT_JSON`) stay configured per-repo exactly as QuranSphere's already are — no change.
7. For Google Play/Apple specifically: grant the shared service account / API key access to each new app in Play Console / App Store Connect's own UI as that app onboards — a one-time, per-app, human action, not something CI can do (see `docs/onboarding.md`'s one-time-manual-tasks list).
