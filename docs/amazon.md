# Amazon Appstore deployment

**Status: implemented and confirmed against Amazon's published App
Submission API docs** (auth endpoint, edit/upload/commit sequence). Not
yet live-tested against a real Amazon Developer account — none exists in
this portfolio yet — but the request/response shapes here are taken
directly from Amazon's own documentation, not guessed.

## One-time setup

1. Register at developer.amazon.com and create the app listing, if you haven't already.
2. **Login with Amazon (LWA) security profile**: developer.amazon.com → Login with Amazon → Create a New Security Profile. This gives you a `client_id` / `client_secret` pair.
3. Note the app's **Amazon App ID** from the Amazon Developer Console (App information).

## Secrets

| Secret | Value |
|---|---|
| `AMAZON_CLIENT_ID` | LWA security profile client id |
| `AMAZON_CLIENT_SECRET` | LWA security profile client secret |

`amazon_app_id` goes in `cicd.yml`, not secrets.

## What happens on deploy

`scripts/store_amazon_deploy.py`:

1. `POST https://api.amazon.com/auth/o2/token` — client_credentials grant, scope `appstore::apps:readwrite`
2. `POST /v1/applications/{appId}/edits` — create an edit
3. `POST /v1/applications/{appId}/edits/{editId}/apks/upload` — upload the APK
4. `GET /v1/applications/{appId}/edits` — re-read the edit to capture its `ETag`
5. `POST /v1/applications/{appId}/edits/{editId}/commit` with `If-Match: <ETag>` — submits the edit for Amazon's review

## Config

```yaml
enabled_platforms: [android]
enabled_stores: [amazon]
build_apk: true   # required — Amazon's API only accepts .apk, not .aab
amazon_app_id: "amzn1.devportal.mobileapp.xxxxxxxx"
```

`load_config.py` rejects a config that enables `amazon` without `build_apk: true`, with a clear error, rather than letting the deploy job fail later on a missing artifact.
