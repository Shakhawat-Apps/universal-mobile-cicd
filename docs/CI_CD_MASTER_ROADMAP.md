# CI/CD master roadmap

Sequencing and dependency order for the universal-mobile-cicd platform.
Status evidence lives in [CI_CD_EXECUTION_STATUS.md](CI_CD_EXECUTION_STATUS.md);
failure modes in [CI_CD_TROUBLESHOOTING.md](CI_CD_TROUBLESHOOTING.md). This file
is the map, not a second copy of either.

## Dependency chain

```
source
  -> CI (format, analyze, unit/widget)          reusable-flutter-ci.yml
       |                                        GATES everything below
       +-> Android build -> AAB -> signer verify reusable-android.yml
       |      -> Google Play  (internal track)   reusable-google-play.yml
       |      -> Samsung / Huawei / Amazon       reusable-{samsung,huawei,amazon}.yml
       +-> iOS build (no-codesign today)         reusable-ios.yml
       |      -> App Store Connect / TestFlight  reusable-appstore.yml
       +-> Firebase backend (independent of builds) reusable-firebase.yml
```

Two properties of this graph are already proven by real runs: CI genuinely
gates the builds, and a `pull_request` can never reach a deploy job.

## Phase status

| Phase | State |
|---|---|
| P1 Bootstrap / onboarding | **DONE, verified** |
| P2 Android signing enforcement | **DONE, verified incl. negative control** |
| P3 Reproducible infrastructure | **DONE, verified incl. negative control** |
| P4 Credential bootstrap | **IN PROGRESS** — tooling done, 2 of 23 credentials exist and both lack permissions |
| P5 Automated QA gates | **DONE** — 21 regression tests; CI gates builds; no gate bypass exists |
| P6 Apple pipeline | code complete, unsigned builds green; **authenticated path untested** |
| P7 Huawei | **DEFERRED** — see below |
| P8 Samsung | code complete, mock-tested; no account credentials |
| P9 Multi-store orchestration | **DONE** — `mobile-pipeline.yml`, independent per-platform jobs, skip cascade proven |
| P10 Credential-free validation | **DONE this session** — 21/21, YAML valid, idempotency proven |
| P11 Final credential bootstrap | **LOCKED** — see [CREDENTIAL_BOOTSTRAP_FINAL_CHECKLIST.md](CREDENTIAL_BOOTSTRAP_FINAL_CHECKLIST.md) |

Most of P5–P10 was already built before this session. The work here was finding
and fixing what was actually broken, not rebuilding it.

## Critical path to a first real deploy

Strictly ordered — each step is blocked by the one above it.

1. **`dart format lib` in QuranSphere, commit, push.** CI gates every build, so
   nothing downstream can run while 60 files are unformatted. *(app repo change)*
2. **Set `PLATFORM_REPO_TOKEN`** on the consumer repo. Without it every deploy
   job 404s at the platform checkout regardless of store credentials.
   *(fixed in code this session; the secret itself is still needed)*
3. **Grant Firebase IAM roles** — 16/16 required permissions currently missing.
4. **Grant Play Console app permissions** — separate from the GCP API link.
5. **Upload the two credentials** at repo scope (`-Scope Repo`; org scope is
   impossible on GitHub Free with private repos).
6. **Enable one store at a time** in `cicd.yml`, verify, then add the next.
7. Apple → Samsung → Amazon as their credentials arrive.

Steps 1 and 2 are credential-independent and are the real blockers today.

## Huawei: deferred, with reasons

Not a credential-fetch task. Three independent blockers:

1. No Huawei developer account exists anywhere in this portfolio.
2. `scripts/store_huawei_deploy.py` authenticates with
   `grant_type=client_credentials` — the API-client mode Huawei began retiring
   in AppGallery Connect 16.2.1 (2026-04-02) in favour of Service Accounts.
3. `docs/huawei.md` records that the `/app-file-info` and `/app-submit` bodies
   were written from public docs and never confirmed against a live API.

Provisioning an API client now would mean provisioning onto a retirement path
for a deploy path that is itself unverified. Revisit as a scoped platform change
adding Service Account support, once an account exists.

## Platform constraints that shape every decision

- **`Shakhawat-Apps` is on GitHub Free.** Organization Actions secrets cannot
  reach *private* repositories; `private`/`selected` visibility needs Team or
  Enterprise. Granting `admin:org` does not lift this. All 16 account-level
  credentials therefore go to **repo scope**, duplicated per app, until the org
  upgrades.
- **Environment protection rules are unavailable** for private repos on Free,
  so the `production` environment exists with zero rules. Manual approval gates
  for production depend on an org upgrade.
- **OIDC / `id-token: write` breaks runs on this account**, so Google Play WIF
  is not usable as shipped. Use the service-account JSON key.
