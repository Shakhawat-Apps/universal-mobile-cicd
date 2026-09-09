# Android signing

## How it works

The platform expects your app's `android/app/build.gradle.kts` (or `.gradle`) to read `android/key.properties` when present and assign that signing config to the `release` build type. A release build must never assign `signingConfigs.debug` or fall back to it:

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
        signingConfig = signingConfigs.findByName("release")
    }
}
```

Current `flutter create` scaffolding may explicitly use `signingConfigs.debug` for
the release build. Replace that wiring before onboarding. The CI workflow now
cryptographically detects this condition and fails before uploading the AAB,
even if all four secret names exist.

At build time, the `android-signing` composite action decodes
`ANDROID_KEYSTORE_BASE64`, proves the alias/store password/key password can
produce a valid signature, records the public certificate SHA-256 fingerprint,
and writes `android/upload-keystore.jks` plus `android/key.properties` before
`flutter build` runs. Both files are deleted at the end of the job regardless
of outcome.

After the AAB is built, CI uses `jarsigner` to verify its JAR signature and
`keytool` to extract its signer certificate. The job succeeds and uploads the
artifact only when that fingerprint exactly matches the supplied release key
and differs from the runner's Android debug certificate. The artifact also
contains `android-signing-verification.txt` with these non-secret fingerprints.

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

- Every `build_mode: release` Android build requires all four credentials to be
  complete and cryptographically valid, including ordinary `build-only` runs.
- Missing, malformed, wrong-password, wrong-alias, debug-certificate, unsigned,
  or wrong-signer input fails the job non-zero before artifact upload.
- A deployable Android artifact additionally requires `build_mode: release`.
- Bootstrap reports Android signing `READY` only when all four repository secret
  names exist and the complete local credential set passes a real signing probe.
  Secret-name presence without local cryptographic validation is `BLOCKED`.

## APK vs. AAB

AAB is always built (it's what Play, and most modern store submissions, expect). Set `build_apk: true` in `cicd.yml` to also produce an APK — required for Amazon Appstore, useful for Samsung/Huawei (which accept either), and for sideload testing.
