# Huawei AppGallery deployment

**Status: auth and upload-URL endpoints confirmed against Huawei's public
docs; the app-file-info/submit steps are implemented per the widely
documented AppGallery Connect Publish API v2 shape but were not
independently re-verifiable from this environment (Huawei's doc portal is
a JS app that couldn't be rendered by automated fetching here).** No
Huawei developer account exists anywhere in this portfolio yet. Before
relying on this in production, dry-run against a real (or sandbox) AGC
app and reconcile `scripts/store_huawei_deploy.py`'s `/app-file-info` and
`/app-submit` request bodies against your current AppGallery Connect API
docs if either call errors.

## One-time setup

1. Register as a Huawei developer and create the app in AppGallery Connect, if you haven't already.
2. AppGallery Connect → your project → **API Client** — create one (or use the default) to get a `client_id` / `client_secret` pair for the Publish API.
3. Note the app's **App ID** from AppGallery Connect (Project setting → General information) — this is Huawei's internal id, not the Android package name.

## Secrets

| Secret | Value |
|---|---|
| `HUAWEI_CLIENT_ID` | API client id from step 2 |
| `HUAWEI_CLIENT_SECRET` | API client secret from step 2 |

`huawei_app_id` goes in `cicd.yml`, not secrets.

## What happens on deploy

`scripts/store_huawei_deploy.py`: gets an OAuth2 token from `https://connect-api.cloud.huawei.com/api/oauth2/v1/token`, requests an upload URL, multipart-uploads the AAB/APK, attaches the resulting file to the app's package info, and submits for release.

## Config

```yaml
enabled_platforms: [android]
enabled_stores: [huawei]
huawei_app_id: "1234567890"
```

Huawei accepts either an AAB or an APK; the job uses whichever `reusable-android.yml` produced (AAB preferred).
