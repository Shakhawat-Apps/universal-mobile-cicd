# CI/CD execution status

Last updated: 2026-10-20. Platform `main` @ `c9fec91` (= `v1.5.0` = `v1`).

This file records **what is proven** and **what is merely configured**. A thing
is only listed as verified if a command or a real Actions run produced the
evidence. See [CI_CD_MASTER_ROADMAP.md](CI_CD_MASTER_ROADMAP.md) for sequencing.

## Test baseline

| Suite | Result | Evidence |
|---|---|---|
| Platform regression | **21/21 pass**, 55s | `python -m unittest discover -s tests -p "test_*.py"` (local, 2026-10-20) |
| Regression on `main` (CI) | pass | runs `34425195517`, `34399090981` @ `c9fec91` |

Baseline before this session was 20 tests. One was added
(`test_platform_checkout_supplies_an_explicit_token`); no existing test was
modified, relaxed, or removed.

## Verified by real Actions runs

| Capability | Evidence |
|---|---|
| App onboarding / bootstrap | `bootstrap-phase1-20260908-171340` 2 green; `bootstrap-create-20260908-172753` 4 green |
| Android release signing, cryptographically enforced | `phase2-signing-…` run `34400758107` @ v1.5.0 — `Cryptographically verify release AAB signer` ✓ |
| Debug-signing rejection (negative control) | branch `negative-debug-signing` correctly **failed** twice |
| Reproducible config / invalid-config rejection | `phase3-repro-…` run `34399949058` ✓; `negative-invalid-config` correctly failed in 14s |
| Flutter CI + Android AAB + iOS no-codesign | `CicdSmokeTestApp` run `33983219624` ✓ |
| Deploy-job skip cascade and `pull_request` deploy guard | every deploy job `skipped` across all runs, including a real `pull_request` trigger |

## NOT TESTED — CREDENTIALS REQUIRED

No store or backend deployment has ever executed. Every Google Play, App Store,
Samsung, Huawei, Amazon and Firebase deploy job in every run has been `skipped`.

| Adapter | Code state | Authenticated path |
|---|---|---|
| Firebase | implemented, mock-tested | **NOT TESTED** — SA has zero IAM roles |
| Google Play | implemented, mock-tested | **NOT TESTED** — SA not granted in Play Console |
| App Store Connect | implemented | **NOT TESTED** — no credentials exist |
| Samsung | implemented, mock-tested | **NOT TESTED** — no credentials exist |
| Amazon | implemented, mock-tested | **NOT TESTED** — no credentials exist |
| Huawei | implemented, mock-tested | **NOT TESTED** — deferred, see roadmap |

"Mock-tested" means `StoreAdapterMockRegression` exercises request construction
against a stubbed transport. It proves the adapter builds the right calls. It
proves nothing about whether the provider accepts them.

## Changed in this session

| File | Change | Verified by |
|---|---|---|
| `.github/workflows/reusable-{firebase,google-play,appstore,samsung,huawei,amazon}.yml` | optional `PLATFORM_REPO_TOKEN` secret; `token:` on the platform checkout; preflight step that self-detects whether a token is needed | new test fails with 18 findings on the pre-change tree, passes after |
| same 6 + `reusable-{android,ios,flutter-ci}.yml`, `mobile-pipeline.yml` | `timeout-minutes` on all 12 step-running jobs | YAML parse + coverage assertion; 21/21 suite |
| `tests/test_regressions.py` | +1 test, no edits to existing tests | 21/21 |
| `docs/CI_CD_{MASTER_ROADMAP,EXECUTION_STATUS,TROUBLESHOOTING}.md`, `docs/CREDENTIAL_BOOTSTRAP_FINAL_CHECKLIST.md` | new | — |

Timeout values are set from the longest run actually observed (Android AAB
28m46s, iOS 15m46s), roughly tripled, so they catch a hung job and never a slow
healthy one.

**Not committed.** All changes are working-tree only, pending authorization.

## Deliberately not changed

- **`mobile-pipeline.yml` has no top-level `permissions:`** and
  `reusable-google-play.yml` has no `id-token: write`. Both omissions are
  load-bearing — see troubleshooting §2. Adding either cannot be validated
  without a real run, and getting it wrong breaks every run at
  `startup_failure`.
- **No `concurrency:` block.** Concurrency belongs in the *caller*, not a
  shared reusable workflow, and `cancel-in-progress` on a deploy pipeline can
  abort a release mid-upload. Left for a caller-side change that can be tested.
- **Android signing secrets.** Untouched; timestamps still `2026-08-14T13:49:2x`.

## Open defects

| # | Defect | Impact |
|---|---|---|
| 1 | ~~Deploy jobs cannot clone the private platform repo~~ | **fixed this session**, needs a real run to confirm |
| 2 | `IOS_TEAM_ID` declared at `reusable-ios.yml:50`, never consumed | dead secret; uploading it is a no-op |
| 3 | Amazon uploads an APK but `build_apk: false` | Amazon deploy would have no artifact |
| 4 | Dependabot vs `toolchain-versions.json` SHA drift | 3 red PRs (#16/#17/#18) |
| 5 | QuranSphere: 60/498 `lib/` files not `dart format` clean | blocks CI, blocks all builds |
| 6 | `production` environment has zero protection rules | GitHub Free cannot add them for private repos |
