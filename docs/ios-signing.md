# iOS signing

iOS is a first-class platform here, not an afterthought — but Apple's signing
model genuinely requires one-time, human-only setup in the Apple Developer
portal / App Store Connect that no script can do for you. This doc separates
what's automated from what you have to do once, by hand.

## What you must do manually (once, per Apple Developer account/app)

1. Enroll in the Apple Developer Program (this is an Apple account-level action, not per-app).
2. In App Store Connect, register the app with its bundle id (must match `ios_bundle_id` in `cicd.yml`).
3. Create a **Distribution certificate** (Apple Developer portal → Certificates) and export it as a `.p12` with a password.
4. Create an **App Store distribution provisioning profile** for the app's bundle id, and download it as `.mobileprovision`.
5. Create an **App Store Connect API key** (App Store Connect → Users and Access → Integrations → App Store Connect API): note the Key ID, Issuer ID, and download the `.p8` private key **once** — Apple only lets you download it a single time.

None of this can be automated from outside Apple's own portals; there is no API that issues you a brand-new certificate/profile without this initial human action.

## What the platform automates from there

Given the artifacts from above, base64-encode and store them as secrets (see [secrets-and-environments.md](secrets-and-environments.md)):

```bash
base64 -i Distribution.p12 | pbcopy       # -> IOS_DISTRIBUTION_CERTIFICATE_BASE64
base64 -i Profile.mobileprovision | pbcopy # -> IOS_PROVISIONING_PROFILE_BASE64
base64 -i AuthKey_XXXX.p8 | pbcopy         # -> ASC_KEY_CONTENT_BASE64
```

From then on, every run:

- `ios-signing` composite action imports the `.p12` into a **fresh temporary keychain scoped to that job** (never your own machine, never persisted) and installs the provisioning profile.
- `flutter build ipa` produces a signed, exportable IPA.
- `store_appstore_upload.sh` uploads it to App Store Connect via `xcrun altool`, authenticated with the API key — no Apple ID or app-specific password stored anywhere.
- The temporary keychain is deleted at the end of the job regardless of outcome.

## CI-only builds don't need any of this

When `app_store` isn't enabled (or the run is `ci-only`/`build-only`), the iOS job runs `flutter build ios --no-codesign` instead — this compiles and validates the iOS target without any signing material, so ordinary CI runs (including every PR) never need Apple secrets at all.

## GoogleService-Info.plist

If your app uses Firebase and keeps `ios/Runner/GoogleService-Info.plist` out of git (as QuranSphere does), set `IOS_GOOGLESERVICE_INFO_PLIST_BASE64` so it gets restored before the build. It's optional for `--no-codesign` CI builds (Firebase reads it at runtime, not build time) but you'll get a warning in the log if it's missing, and a real archive build may need it present if any build-phase script expects it (e.g. Crashlytics dSYM upload).

## TestFlight vs. full App Store release

`store_appstore_upload.sh` always uploads the build to App Store Connect, which is what makes it available on TestFlight. Submitting that build for public App Store review is a deliberate manual step in App Store Connect (release notes, screenshots, and compliance questions live there) — this platform does not auto-submit for review.
