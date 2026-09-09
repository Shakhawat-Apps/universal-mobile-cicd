# Canonical CI/CD architecture

This repository is the single source of truth for the shared mobile pipeline.
Consumer applications keep only two CI/CD files: `.github/cicd.yml` for app
configuration and `.github/workflows/ci-cd.yml` for the reusable-workflow call.

## Canonical components

| Component | Canonical location | Responsibility |
|---|---|---|
| Entrypoint | `.github/workflows/mobile-pipeline.yml` | Load validated config and gate builds/deployments |
| Reusable jobs | `.github/workflows/reusable-*.yml` | CI, platform builds, and provider adapters |
| Composite actions | `actions/*/action.yml` | Setup, validation, signing, naming, and verification |
| Runtime scripts | `scripts/` | Config parsing, provider adapters, security checks, and signer verification |
| App schema | `schemas/app-cicd.schema.json` | Authoritative consumer configuration contract |
| Consumer templates | `templates/cicd.yml`, `templates/ci-cd.yml` | Files copied or generated into app repositories |
| Version manifest | `toolchain-versions.json` | Canonical platform, toolchain, runner, action, and dependency pins |
| Regression suite | `tests/test_regressions.py` | Bootstrap, signing, policy, security, and mocked-adapter regressions |

Root-level workflow/action duplicates are not canonical and must not be added.
Provider documents describe adapters; they do not override the schema, workflow
graph, signing documents, or version manifest.

## Execution and trust boundaries

1. A consumer pins `mobile-pipeline.yml` to an immutable release tag or full SHA.
2. The configuration job validates `.github/cicd.yml` against the schema and then
   applies semantic checks, including platform identifiers and Firebase mapping.
3. Tests and builds run only after configuration succeeds.
4. Release Android artifacts are uploaded only after signer verification succeeds.
5. Store/Firebase jobs require explicit enablement, deploy-capable mode, successful
   prerequisites, and complete credentials. Absence never becomes a silent success.

Credential values cross only the GitHub secret boundary into the job that needs
them. They are not configuration, are never committed, and are never read back.

## Readiness vocabulary

- `READY`: enabled and locally validated credentials are verifiably present.
- `BLOCKED`: enabled, but only a partial or staged-unavailable credential set exists.
- `DISABLED`: capability is not enabled in app configuration.
- `NOT_CONFIGURED`: enabled but no credential set exists yet.
- `FAILED`: invalid configuration/credentials or an execution safety gate failed.

`FAILED` is terminal and non-zero. `DISABLED` and `NOT_CONFIGURED` are factual
states, not claims that a deployment or signed build succeeded.

Historical evidence such as `docs/migration-quransphere.md` is preserved for audit
context but is not a current architecture or configuration source.
