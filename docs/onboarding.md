# Onboarding a new app

Takes about 10 minutes for a standard Flutter app with no existing CI/CD.

## 1. Copy the two starter files

From this repo:

```
templates/cicd.yml   -> <app repo>/.github/cicd.yml
templates/ci-cd.yml  -> <app repo>/.github/workflows/ci-cd.yml
```

## 2. Fill in `.github/cicd.yml`

At minimum, set:

- `android_application_id` / `ios_bundle_id` for the platforms you're building
- `enabled_platforms` — only list platforms this app actually builds for
- `flutter_version` — pin an exact version if you want reproducible builds; `stable` tracks whatever's current

Leave `enabled_stores: []` and `deployment_mode: build-only` until you're ready to deploy — this gives you working CI + signed build artifacts with zero deployment risk.

Validate it locally before pushing (optional but recommended):

```bash
pip install pyyaml jsonschema
python path/to/universal-mobile-cicd/scripts/validate_config.py .github/cicd.yml
```

## 3. Remove any existing ad hoc CI/CD

If the app repo already has hand-rolled workflow files, retire them rather than running two pipelines side by side — see [migration-quransphere.md](migration-quransphere.md) for the exact process used on QuranSphere, which generalizes directly.

## 4. Push and watch it run

`ci-cd.yml` fires on every push and PR. On a PR you'll see CI (analyze/format/test) and, once you set `deployment_mode: build-only` or `full`, the platform build jobs too — no deploy jobs run on a PR no matter what.

## 5. When you're ready to deploy

1. Add the store(s) to `enabled_stores` in `cicd.yml` (and/or `firebase_enabled: true` for backend deploys — see [firebase.md](firebase.md)).
2. Configure that store's secrets (see [secrets-and-environments.md](secrets-and-environments.md) and the per-store doc).
3. Either push a version tag (`git tag v1.0.0 && git push --tags`) — the caller template forces `deployment_mode: full` on any tag push, regardless of `cicd.yml`'s default — or set `deployment_mode: full`/`deploy-only` in `cicd.yml` directly, or override via manual `workflow_dispatch`.

A store you haven't listed in `enabled_stores` never gets a job at all. A store you've listed but haven't configured secrets for fails loudly with the exact missing secret names — it never deploys "empty" and never silently no-ops. The same is true for `firebase_enabled`.

## One-time manual tasks vs. what's automated after

**One-time, human-only, cannot be automated** (do these once per app, outside this platform):
- Create the Google Play / Apple Developer / Samsung / Huawei / Amazon developer accounts and agree to their terms.
- Register the app in each store's console for the first time (package/bundle id, initial listing).
- Apple: certificate + provisioning profile issuance, App Store Connect API key creation.
- Google Play: link a GCP project, create the deploy service account.
- Firebase: `firebase init` once to create `firebase.json`, create the deploy service account.
- Store listing metadata — screenshots, descriptions, content ratings, privacy policy links, anything a store's own review process requires a human to fill in or attest to.

**Automated by this platform once the above is done**: builds, Android upload-key signing, iOS codesigning/archive/export, Firebase resource deploys, store uploads (Google Play/App Store/Samsung/Huawei/Amazon), artifact generation and naming, version/ID consistency checks, and release orchestration end to end from a single tag push.

## Field reference

See [schemas/app-cicd.schema.json](../schemas/app-cicd.schema.json) for the complete, authoritative field list with descriptions and defaults.
