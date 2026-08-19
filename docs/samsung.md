# Samsung Galaxy Store deployment

**Status: implemented against Samsung's publicly documented Seller API
shape, not yet live-tested against a real Samsung Seller account** — no
Galaxy Store developer account exists anywhere in this portfolio yet.
Confirm the exact JWT claims and endpoint paths below against your own
Seller Portal → Assistance → API Service documentation before relying on
this in production; Samsung's docs are account/region-versioned and
`scripts/store_samsung_deploy.py`'s module docstring flags exactly which
parts to double check.

## One-time setup

1. Register as a Samsung Seller (developer.samsung.com/galaxystore) and publish at least one app version manually the first time, if you haven't already — the Seller API manages *updates* to an existing listing.
2. Seller Portal → Assistance → API Service → create a **service account**. This gives you:
   - a service account id
   - a generated private key (PEM) — this is what signs the auth JWT
3. Note your **Seller ID** from the Seller Portal account settings.

## Secrets

| Secret | Value |
|---|---|
| `SAMSUNG_SERVICE_ACCOUNT_ID` | service account id from step 2 |
| `SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY` | the PEM private key from step 2 |
| `SAMSUNG_SELLER_ID` | your Seller Portal seller id |

`samsung_app_id` (the Galaxy Store app id, not the Android package name) goes in `cicd.yml`, not secrets — it's not sensitive.

## What happens on deploy

`scripts/store_samsung_deploy.py`: signs a JWT with your private key, exchanges it for an access token at `https://devapi.samsungapps.com/auth/accessToken`, opens an upload session, uploads the AAB/APK, attaches it to the app's content, and submits for review. Every step fails loudly with the HTTP response body on error, rather than guessing at what went wrong.

## Config

```yaml
enabled_platforms: [android]
enabled_stores: [samsung]
samsung_app_id: "000012345678"
```

Samsung accepts either an AAB or an APK; the job uses whichever `reusable-android.yml` produced (AAB preferred).
