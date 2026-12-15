# Blockers

Only items that genuinely cannot be resolved from inside this repository.
Each states the exact external action required. Last verified 2026-12-13.

## B1 — `HUWAEI_SERVICES_ACCOUNT_JSON` is misspelled (ACTION REQUIRED)

**Severity: high — fails silently.**

The central repo has a secret named `HUWAEI_SERVICES_ACCOUNT_JSON`. The
canonical name is `HUAWEI_SERVICE_ACCOUNT_JSON`. Two separate typos:

| Configured | Canonical | Difference |
|---|---|---|
| `HUWAEI` | `HUAWEI` | A and W transposed |
| `SERVICES` | `SERVICE` | extra `S` |

Nothing errors. The Huawei adapter looks up the canonical name, finds nothing,
and reports "credential not configured" indefinitely.

**Fix:** add the secret again under the correct name, then delete the typo:

```bash
gh secret set HUAWEI_SERVICE_ACCOUNT_JSON --repo Shakhawat-Apps/universal-mobile-cicd < path/to/key.json
gh secret delete HUWAEI_SERVICES_ACCOUNT_JSON --repo Shakhawat-Apps/universal-mobile-cicd
python services/vault/provisioner.py --repo Shakhawat-Apps/universal-mobile-cicd   # must exit 0
```

Detected by `audit_secret_names` (similarity 0.945) and guarded by
`test_real_huawei_typo_is_caught`.

## B2 — `APP_REPO_TOKEN` is not set (blocks the zero-YAML proof)

`build-any-repo.yml` clones the target app repo. Its workflow `GITHUB_TOKEN`
is scoped to the central repository only and answers an unauthorised private
read with **404, not 403**.

**Exact permission required** — derived from the only app-repo operation the
workflow performs (`actions/checkout` with `repository:`, i.e. a git clone):

* Fine-grained PAT: **Repository permissions → Contents → Read-only**, scoped
  to the app repositories. Nothing else.
* Or a GitHub App installation token with `contents: read`.

Metadata is implicitly granted. No `workflow`, `actions`, `packages` or write
permission is needed; the unauthenticated public-repo probe in the preflight
needs no permission at all.

```bash
gh secret set APP_REPO_TOKEN --repo Shakhawat-Apps/universal-mobile-cicd
```

## B3 — GitHub App does not exist

`GH_APP_ID`, `GH_APP_PRIVATE_KEY`, `GH_WEBHOOK_SECRET` are all absent. The App
must be created in GitHub's UI; App IDs and private keys cannot be fabricated.
Required App permissions: Contents read, Metadata read, Actions read/write
(to dispatch), plus the `push`, `installation` and `installation_repositories`
webhook events.

## B4 — No webhook host

The receiver runs and is tested locally but has never processed a real GitHub
delivery, because nothing hosts it. **This does not block zero-per-app-YAML** —
`build-any-repo.yml` is directly runnable by hand or on a schedule with no
host at all. Only push-triggered automation needs B3 + B4.

## B5 — No store credential has ever authenticated

Zero authenticated API calls to any provider. Previously verified: the Firebase
service account holds **0 of 16** required IAM permissions, and the Play service
account returns `PERMISSION_DENIED`. Store credentials now exist on the central
repo but **their validity is unproven** — presence is not permission.

## B6 — QuranSphere golden tests (decision required, 4 sessions open)

42 of 43 failures are golden pixel diffs of **0.36%–1.55%** — font
rasterisation differing between the machine that generated the goldens and
Ubuntu CI. Not application defects. Three options were put forward; none
chosen. I will not weaken the assertions without that decision.

The 43rd, `quran.db is a valid asset (loadable)`, may be genuine and is still
uninvestigated.

## B7 — GCP infrastructure-as-code not written

`gcloud` cannot be run here, so Terraform for Cloud Run / Pub/Sub / Cloud SQL /
Secret Manager / Cloud Storage would be committed untested. Deliberately
omitted rather than shipped unverified.
