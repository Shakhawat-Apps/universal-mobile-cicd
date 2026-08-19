# App Store Connect deployment

See [ios-signing.md](ios-signing.md) for the full signing story — this doc
covers just the upload/secrets side.

## Secrets

| Secret | Where to get it |
|---|---|
| `ASC_KEY_ID` | App Store Connect → Users and Access → Integrations → App Store Connect API |
| `ASC_ISSUER_ID` | Same page, shown above the key list |
| `ASC_KEY_CONTENT_BASE64` | `base64 -i AuthKey_<ASC_KEY_ID>.p8` — downloadable from Apple **once**, immediately after creating the key |

Give the API key at least the "Developer" or "App Manager" role — enough to upload builds. Broader roles work too but aren't necessary for this.

## What happens on deploy

`store_appstore_upload.sh` places the `.p8` at `~/.appstoreconnect/private_keys/AuthKey_<id>.p8` (the path `xcrun altool` expects) and runs:

```bash
xcrun altool --upload-app --type ios --file <ipa> --apiKey <ASC_KEY_ID> --apiIssuer <ASC_ISSUER_ID>
```

The key file is deleted immediately after (`trap ... EXIT`), whether the upload succeeds or fails.

## Config

```yaml
enabled_platforms: [ios]
enabled_stores: [app_store]
ios_export_method: app-store   # or ad-hoc / enterprise / development for other distribution
release_track: production      # or 'testflight'/'internal' if you don't want the production-environment gate
```

Setting `enabled_stores: [app_store]` automatically forces a codesigned archive/IPA build (`ios_codesign` becomes true) even if you didn't set it explicitly.
