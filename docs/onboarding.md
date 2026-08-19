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

1. Add the store(s) to `enabled_stores` in `cicd.yml`.
2. Configure that store's secrets (see [secrets-and-environments.md](secrets-and-environments.md) and the per-store doc).
3. Set `deployment_mode: full` (or `deploy-only` if you want to skip CI on the deploying run).
4. Push to `main` (or run the workflow manually via `workflow_dispatch`).

A store you haven't listed in `enabled_stores` never gets a job at all. A store you've listed but haven't configured secrets for fails loudly with the exact missing secret names — it never deploys "empty" and never silently no-ops.

## Field reference

See [schemas/app-cicd.schema.json](../schemas/app-cicd.schema.json) for the complete, authoritative field list with descriptions and defaults.
