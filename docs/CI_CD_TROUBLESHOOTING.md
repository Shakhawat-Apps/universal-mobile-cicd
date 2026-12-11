# CI/CD troubleshooting

Failure modes actually observed in this portfolio, with the root cause that was
confirmed rather than guessed. Ordered by how much time each one costs if you
don't know it.

## 1. A deploy job fails immediately after "Validate secrets" with a 404

**Symptom.** `Checkout universal-mobile-cicd scripts` fails. The message reads
as though the repository does not exist, or as though the `ref` is wrong.

**Cause.** The default `GITHUB_TOKEN` is scoped to the *calling* repository. It
cannot clone a different private repository, and GitHub answers an
unauthorized private read with **404, not 403** — so the error actively
misdirects you toward a typo'd repo name or a missing tag.

**Fix.** Set a `PLATFORM_REPO_TOKEN` repository secret on the consumer app repo
(a PAT or GitHub App token with read access to `universal-mobile-cicd`). Every
deploy workflow declares it as an optional secret and passes it to
`actions/checkout`; `secrets: inherit` carries it down the whole call graph.
Alternatively make the platform repo publicly readable, in which case no token
is needed and the preflight detects that automatically.

**Why it stayed hidden.** Every deploy job in every run so far has been
`skipped` (`enabled_stores: []`, `firebase_enabled: false`), so the step never
executed. The Android/iOS *build* jobs are unaffected — they consume composite
actions (`actions/verify-android-aab@v1.5.0`), which the Actions service
resolves under the organization access policy instead of cloning.

**The misleading signal.**
`gh api repos/Shakhawat-Apps/universal-mobile-cicd/actions/permissions/access`
returns `{"access_level":"organization"}`. That looks like it authorizes the
clone. It does not — it only governs whether other org repos may *use* actions
and reusable workflows from this repo.

Guarded by `test_platform_checkout_supplies_an_explicit_token`.

## 2. The entire run fails at `startup_failure` before any job starts

**Cause.** Declaring `permissions: id-token: write` *anywhere* in the
reusable-workflow call graph — even scoped to a single workflow that the run's
`if:` conditions never reach. Root-caused by bisection against real runs; it
appears to be an OIDC entitlement restriction on this specific account/plan,
not a syntax error.

**Consequence.** Google Play Workload Identity Federation cannot be used as
shipped. `reusable-google-play.yml` deliberately omits `id-token: write`, and
`mobile-pipeline.yml` deliberately has no top-level `permissions:` block for
the same reason. Use `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` instead.

**Do not "fix" this** by adding a `permissions:` block back without testing it
on a real run first. Both omissions are load-bearing and commented in place.

## 3. A credential passes local validation but every API call returns 403

**Cause.** `bootstrap.ps1 -Action ValidateCreds` checks *format* only — that a
file is valid JSON with the expected keys, or PEM-shaped. It never proves the
credential works. A service-account key can be cryptographically perfect and
hold zero IAM roles.

**How to tell the two apart.** Mint a token and make one read-only call. If the
token mints but the call returns 403, the key is live and the *grant* is
missing. Check `error.status`:

- `PERMISSION_DENIED` → the API is enabled; the principal has no role. Grant roles.
- `SERVICE_DISABLED` → the API itself is off. Enable the API first.

Both were observed as `PERMISSION_DENIED` on 2026-10-20 for the Firebase and
Play service accounts.

**Enabling an API does not grant access.** These are two independent steps, and
Play Console app-level permissions are a third, separate from the GCP API link.

## 4. Platform regression fails on a Dependabot PR with an `AssertionError` on a SHA

**Cause.** `test_all_action_references_are_immutable` asserts that every action
SHA in a workflow matches the pin recorded in `toolchain-versions.json`.
Dependabot bumps the SHA in the workflow but cannot update the manifest, so the
two disagree and the test correctly fails.

**Fix.** Update the matching entry in `toolchain-versions.json` in the same PR.
This is working as designed — do not relax the test.

## 5. QuranSphere CI fails at "Check formatting"

**Cause.** 60 of 498 files under `lib/` in the committed tree are not
`dart format` clean. This is app source, not a platform problem, and CI gates
the Android/iOS builds, so nothing downstream runs.

**Fix.** `dart format lib` in the app repo and commit. Verify with
`dart format --output=none --set-exit-if-changed lib`, which writes nothing.

## 6. Amazon deploy has no artifact to upload

**Cause.** `scripts/store_amazon_deploy.py` uploads an **APK**
(`/edits/{id}/apks/upload`), but QuranSphere's `cicd.yml` sets
`build_apk: false`. Enabling the Amazon store without also enabling the APK
build produces a deploy job with nothing to send.

**Fix.** Set `build_apk: true` when `amazon` is in `enabled_stores`.

## Diagnostic commands

```bash
# Which secret names exist (never values)
gh secret list --repo Shakhawat-Apps/QuranSphere

# Why a run failed, without opening a browser
gh run view <run-id> --log-failed | tail -40

# Is the org plan the constraint? (org secrets need Team for private repos)
gh api orgs/Shakhawat-Apps --jq .plan.name

# Local, non-destructive credential format check
./bootstrap.ps1 -Action ValidateCreds -App quransphere

# Full platform regression suite
python -m unittest discover -s tests -p "test_*.py"
```
