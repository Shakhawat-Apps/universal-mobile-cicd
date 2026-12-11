# Phase 11 — final credential bootstrap (LOCKED)

**Do not execute any step in this file until explicitly authorized.**

No credential values appear here and none ever should. This file lists names,
file paths, scopes and validation commands only.

Canonical names below are derived from `.github/workflows/reusable-*.yml`
(`secrets:` blocks — authoritative), and agree exactly with the maps in
`bootstrap-new-app.ps1:272-294` and `bootstrap.ps1:90-115`. 23 secrets total.

## Scope rule for this account

`Shakhawat-Apps` is on **GitHub Free** and both repos are **private**, so
organization secrets cannot be consumed at all. **Every credential goes to repo
scope.** `bootstrap.ps1 -Scope Org` fails closed with that reason.

## Platform access (do this first — it is not a provider credential)

| Secret | Scope | Why |
|---|---|---|
| `PLATFORM_REPO_TOKEN` | repo | A PAT or GitHub App token with **read** access to `universal-mobile-cicd`. Without it every deploy job 404s at the platform checkout. See troubleshooting §1. |

## Firebase

| Secret | Local path | Status |
|---|---|---|
| `FIREBASE_SERVICE_ACCOUNT_JSON` | `credentials\quransphere\firebase-service-account.json` | **staged, format-valid** |
| `IOS_GOOGLESERVICE_INFO_PLIST_BASE64` | `credentials\quransphere\google-service-info.plist` | optional; only if the plist is uncommitted |

Identity: `firebase@powerful-vertex-499711-n9.iam.gserviceaccount.com`
Project: `powerful-vertex-499711-n9` (verified reachable; matches `.firebaserc`
and every `appId` in `firebase.json`).

**Blocked on IAM — 16 of 16 required permissions missing.** Cloud Console →
IAM & Admin → IAM → project `powerful-vertex-499711-n9` → Grant access →
that principal → add:

- `roles/firebaserules.admin` — `firebaserules.rulesets.{create,get,list}`, `firebaserules.releases.{create,update,get,list}` (covers `firestore:rules` **and** `storage`)
- `roles/datastore.indexAdmin` — `datastore.indexes.{create,get,list,update}`
- `roles/firebase.viewer` — `firebase.projects.get`, `resourcemanager.projects.get`
- `roles/serviceusage.serviceUsageConsumer` — `serviceusage.services.use`

Then re-probe. Only if `storage.buckets.{get,list}` is still missing, add
`roles/storage.legacyBucketReader` — **not** `roles/storage.admin`.

## Google Play

| Secret | Local path | Status |
|---|---|---|
| `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` | `credentials\shared\google-play-service-account.json` | **not staged** — key exists at `Downloads\Google Services Json.playstore.json` |
| ~~`GOOGLE_PLAY_WIF_PROVIDER`~~ | — | **do not configure** — WIF needs `id-token: write`, which breaks every run |
| ~~`GOOGLE_PLAY_WIF_SERVICE_ACCOUNT`~~ | — | same |

Identity: `apps-98@powerful-vertex-499711-n9.iam.gserviceaccount.com`
Package: `com.quransphere.quran` · track: `internal`

**Blocked on Play Console grant.** Play Console → Users and permissions →
invite that address if absent → App permissions → add `com.quransphere.quran` →
grant exactly:

- View app information and download bulk reports (read-only)
- Create, edit, and delete draft releases
- Release to testing tracks

Do **not** grant production release rights while `release_track: internal`.
Enabling the Android Publisher API does not grant app access — separate step.

## Apple

| Secret | Local path |
|---|---|
| `ASC_KEY_ID` | `credentials\shared\asc-key-id.txt` |
| `ASC_ISSUER_ID` | `credentials\shared\asc-issuer-id.txt` |
| `ASC_KEY_CONTENT_BASE64` | `credentials\shared\asc-api-key.p8` (helper base64-encodes) |
| `IOS_DISTRIBUTION_CERTIFICATE_BASE64` | `credentials\shared\ios-distribution.p12` |
| `IOS_DISTRIBUTION_CERTIFICATE_PASSWORD` | `credentials\shared\ios-distribution-password.txt` |
| `IOS_PROVISIONING_PROFILE_BASE64` | `credentials\quransphere\ios-provisioning-profile.mobileprovision` |
| `IOS_TEAM_ID` | `credentials\shared\ios-team-id.txt` — **dead secret**, declared at `reusable-ios.yml:50` but never consumed. Skip until the workflow uses it. |

All missing. The `.p12` export requires a macOS Keychain. The profile must be an
App Store distribution profile for exactly `com.quransphere.quran`.

## Samsung

`SAMSUNG_SERVICE_ACCOUNT_ID`, `SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY` (PEM),
`SAMSUNG_SELLER_ID` → `credentials\shared\samsung-*`. All missing. Requires one
manually published version first. `samsung_app_id` goes in `cicd.yml`, not
secrets. **The service-account private key is not the IAP public key** — do not
interchange them.

## Amazon

`AMAZON_CLIENT_ID`, `AMAZON_CLIENT_SECRET` → `credentials\shared\amazon-*`.
All missing. Also set `build_apk: true` — the adapter uploads an APK and the app
currently builds none.

## Huawei — do not provision

`HUAWEI_CLIENT_ID` / `HUAWEI_CLIENT_SECRET` exist as canonical names, but see
the roadmap: no developer account, deprecated auth mode, unverified submit path.

## Secrets vs variables

Everything above is a **secret**. These are **not** secrets and belong in
`cicd.yml`: `firebase_project_id`, `android_application_id`, `ios_bundle_id`,
`release_track`, `samsung_app_id`, `huawei_app_id`, `amazon_app_id`.

## Encoding

Base64 is applied **by the helper**, not by you. Save the raw `.p8`, `.p12`,
`.jks`, `.mobileprovision` and `.plist` files; `bootstrap.ps1` encodes
`binary-base64` / `pem-base64` kinds at upload time. Do not pre-encode — it
would double-encode.

## Validation, then upload

```powershell
# 1. format check only; prints names, never values
.\bootstrap.ps1 -Action ValidateCreds -App quransphere

# 2. what the repo already has, by name
.\bootstrap.ps1 -Action ListSecrets -App quransphere -Repo Shakhawat-Apps/QuranSphere

# 3. upload — idempotent; existing names are reused, never replaced
.\bootstrap.ps1 -Action Upload -App quransphere -Repo Shakhawat-Apps/QuranSphere -Scope Repo
```

`-ForceUpload` is reserved for an intentional, separately approved rotation.
**Never use it against the four `ANDROID_*` secrets** — they are valid and in
use (stamped `2026-08-14T13:49:2x`).

## Final verification sequence

1. `ValidateCreds` → every intended credential `[ok]`.
2. Authenticated read-only probe per provider; require a non-403. Distinguish
   `PERMISSION_DENIED` (grant missing) from `SERVICE_DISABLED` (API off).
3. `firebase deploy --dry-run` for the backend; Play `edits.insert` followed
   immediately by `edits.delete` — **never `commit`**.
4. `Upload -Scope Repo`, then `ListSecrets` to confirm names landed.
5. Enable **one** store in `cicd.yml`, run, confirm green, then the next.
6. `Matrix` last — it reports evidence, not file presence, and will stay
   `BLOCKED` until a signed-artifact comparison has actually run.
