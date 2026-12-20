# Test results

Regenerate with:

```bash
python -m unittest discover -s tests -p "test_*.py"
python scripts/security_scan.py
python scripts/validate_workflow_graph.py
python services/vault/provisioner.py --repo Shakhawat-Apps/universal-mobile-cicd
```

## Latest run — 2026-12-13, commit `6475f30`+

| Suite | Result |
|---|---|
| Full regression suite | **276 / 276 pass**, 1 skipped (live Postgres) |
| Security scanner | pass (no tracked credentials, keys or tokens) |
| Workflow call-graph validator | pass |
| Secret-name auditor | **exit 1 — 1 misspelled name** (see BLOCKERS.md B1) |

Growth: 20 → 35 → 47 → 66 → 92 → 118 → 142 → 167 → 174 → 197 → 222 → 250 → 276. No test has been
deleted, skipped or weakened to achieve a pass.

## What the suite actually exercises

| Class | Tests | Notes |
|---|---|---|
| `BootstrapHarness` | 5 | onboarding script, real subprocesses |
| `SigningRegression` | 2 | real keystore generation + jarsigner |
| `StaticPolicyRegression` | 7 | SHA pinning, toolchain manifest, security scan |
| `StoreAdapterMockRegression` | 5 | request construction, **stubbed transport** |
| `AppRegistryRegression` | 14 | collision detection per environment |
| `FlutterDetectorRegression` | 12 | synthetic repo fixtures |
| `WebhookReceiverRegression` | 19 | HMAC, dedup, branch gating |
| `JobStoreRegression` | 26 | lease/retry/dead-letter, controllable clock |
| `WorkerAndArtifactRegression` | 26 | real subprocess builds, full lifecycle |
| `ManagementApiRegression` | 24 | real HTTP server over loopback |
| `VaultProvisioningRegression` | 32 | libsodium round-trip, isolation refusal |
| `RuntimeConfigRegression` | 2 | fail-closed config mapping |

## Explicitly NOT verified

These are **not** failures; they are untested paths, and no test claims otherwise.

| Capability | State |
|---|---|
| Any store upload | **never performed**, any provider |
| Any authenticated provider API call | **zero** |
| `flutter build` through the worker | never run |
| A real GitHub webhook delivery | never received |
| `build-any-repo.yml` on CI | never executed |
| Signed AAB on QuranSphere itself | never produced |
| iOS signing / IPA | never produced |

`StoreAdapterMockRegression` uses a stubbed transport. It proves the adapters
build correct requests. It proves nothing about whether a provider accepts
them, and must not be cited as integration evidence.
