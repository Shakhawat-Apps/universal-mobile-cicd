# App onboarding

The canonical onboarding procedure is [app-onboarding.md](app-onboarding.md).
This compatibility page is intentionally short so manual and one-command guidance
cannot drift apart.

- Configuration contract: [app-cicd.schema.json](../schemas/app-cicd.schema.json)
- Canonical architecture: [architecture.md](architecture.md)
- Credentials/readiness: [secrets-and-environments.md](secrets-and-environments.md)
- Android signing: [android-signing.md](android-signing.md)
- Version upgrades: [versioning.md](versioning.md)
- Failures: [troubleshooting.md](troubleshooting.md)

Use `bootstrap-new-app.ps1` for create-or-detect onboarding. It performs mandatory
schema/caller validation even when the legacy `-Validate:$false` switch is passed.
Manual onboarding means copying the two files from `templates/`, replacing detected
app identifiers, and running the same validators; it does not bypass any safety gate.
