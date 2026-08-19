# Android signing

## How it works

The platform expects your app's `android/app/build.gradle.kts` (or `.gradle`) to follow the standard Flutter convention: read `android/key.properties` if it exists, define a `release` signing config from it, and fall back to debug signing only when the file is absent (this is what `flutter create` scaffolds, and what QuranSphere already has — see `android/app/build.gradle.kts`):

```kotlin
val keystoreProperties = Properties()
val keystorePropertiesFile = rootProject.file("key.properties")
val hasReleaseKeystore = keystorePropertiesFile.exists()
if (hasReleaseKeystore) {
    keystorePropertiesFile.inputStream().use { keystoreProperties.load(it) }
}
// ...
signingConfigs {
    if (hasReleaseKeystore) {
        create("release") { /* read from keystoreProperties */ }
    }
}
buildTypes {
    release {
        signingConfig = if (hasReleaseKeystore) signingConfigs.getByName("release") else signingConfigs.getByName("debug")
    }
}
```

If your app doesn't have this yet, `flutter create` generates it by default in recent Flutter versions — check `android/app/build.gradle.kts`.

At build time, the `android-signing` composite action decodes `ANDROID_KEYSTORE_BASE64` and writes `android/upload-keystore.jks` + `android/key.properties` before `flutter build` runs. Both files are deleted at the end of the job regardless of outcome.

## One-time setup

1. Generate an upload keystore if you don't already have one:
   ```bash
   keytool -genkey -v -keystore upload-keystore.jks -keyalg RSA -keysize 2048 -validity 10000 -alias upload
   ```
   **Back this up somewhere safe outside git.** Losing it means you can no longer publish updates to an existing Play Store listing under the same app.
2. Base64-encode it and set the four secrets:
   ```bash
   base64 -w0 upload-keystore.jks   # -w0 on Linux; on macOS: base64 -i upload-keystore.jks
   ```
   - `ANDROID_KEYSTORE_BASE64` — output of the above
   - `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`, `ANDROID_KEY_PASSWORD` — whatever you set when generating the keystore

## Debug vs. release signing in CI

- `build-only`/`ci-only` builds: signing is attempted if the secrets are present, but **not required** — if they're absent, `flutter build` still runs and Gradle falls back to debug signing, matching what happens for any local `flutter build` without a `key.properties`.
- `google_play` deployment: signing is **required**. `reusable-android.yml` is called with `require_release_signing: true` whenever Google Play deployment is enabled, so a missing/incomplete keystore secret fails the job outright rather than shipping a debug-signed AAB to Play.

## APK vs. AAB

AAB is always built (it's what Play, and most modern store submissions, expect). Set `build_apk: true` in `cicd.yml` to also produce an APK — required for Amazon Appstore, useful for Samsung/Huawei (which accept either), and for sideload testing.
