# Deployment readiness

**Not production ready.** No application has been built, signed, uploaded or
released through this platform.

## Ready to run now

| Capability | How |
|---|---|
| Detect Flutter apps in any checkout | `python scripts/detect_flutter_apps.py <path> --repository owner/name` |
| Validate the portfolio registry | `python scripts/app_registry.py validate` |
| Audit secret names on a repo | `python services/vault/provisioner.py --repo owner/name` |
| Management API | `API_READ_TOKEN=.. API_ADMIN_TOKEN=.. python services/api/server.py` |
| Webhook receiver (no credentials) | `WEBHOOK_SECRET=x CENTRAL_REPO=owner/repo DRY_RUN=true python services/webhook/receiver.py` |
| Full regression suite | `python -m unittest discover -s tests -p "test_*.py"` |

## Gate list — each must pass before any production release

- [ ] B1: Huawei secret name corrected; auditor exits 0
- [ ] B2: `APP_REPO_TOKEN` set (Contents: Read only)
- [ ] `build-any-repo.yml` executes green against QuranSphere
- [ ] QuranSphere CI green (B6 golden-test decision)
- [ ] One signed AAB produced **for QuranSphere itself** with signer verified
- [ ] Firebase SA holds its 4 IAM roles (currently 0/16 permissions)
- [ ] Play SA granted app permission; a non-403 read observed
- [ ] One internal-track upload succeeds and is confirmed by the provider
- [ ] `production` environment has protection rules (needs a paid GitHub plan)

## Standing constraints

* `Shakhawat-Apps` is on **GitHub Free**: org secrets cannot reach private
  repos, and environment protection rules are unavailable for them.
* OIDC `id-token: write` breaks every run on this account, so Google Play
  Workload Identity Federation is unusable; use the service-account key.
* Production store release requires explicit authorization and is not
  automated.
