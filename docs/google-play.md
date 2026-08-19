# Google Play deployment

Uses the Play Developer API (`androidpublisher` v3) directly — no fastlane
dependency. `scripts/store_google_play_deploy.py` creates an edit, uploads
the AAB as a new bundle, assigns it to the requested track, and commits the
edit.

## One-time setup: link a Google Cloud project to Play Console

1. In Play Console → Setup → API access, link (or create) a Google Cloud project.
2. In that GCP project, create a service account.
3. Back in Play Console API access, grant that service account the permissions it needs (at minimum: Release to production/testing tracks, and view app information) for the specific app(s) it should manage.

From here you have two auth options — pick one.

## Option A (preferred where available): Workload Identity Federation

No long-lived key ever touches GitHub. GitHub's own OIDC token is exchanged for a short-lived Google credential at run time.

**Known limitation on this portfolio's account**: this requires the workflow to request `permissions: id-token: write`. During real-run validation against `Shakhawat1610/QuranSphere`, declaring `id-token: write` **anywhere** in the reusable-workflow call graph — even scoped to just `reusable-google-play.yml`, not the caller — reliably made the *entire* triggering run fail with `startup_failure` before any job could start. This was root-caused by bisecting against real Actions runs (not guessed), and looks like an OIDC/id-token entitlement restriction on this specific GitHub account/plan rather than a bug in the workflow syntax. Because of this, `reusable-google-play.yml` ships **without** `id-token: write` declared, so the platform works by default for everyone on this portfolio. If your account/repo has confirmed OIDC support, re-add `id-token: write` under that file's `permissions:` block (workflow-level or scoped to the `deploy` job) in a fork or override before relying on this path — otherwise use Option B below, which needs no special permission.

1. In the GCP project: **IAM & Admin → Workload Identity Federation** → create a pool and a provider for GitHub Actions (issuer `https://token.actions.githubusercontent.com`), restricted at minimum to this repository (`assertion.repository == 'Shakhawat1610/<repo>'`).
2. Grant the pool's identity `roles/iam.workloadIdentityUser` on the service account created above, and allow it to impersonate that service account.
3. Set repo secrets (or variables — these aren't sensitive on their own):
   - `GOOGLE_PLAY_WIF_PROVIDER` — the provider's full resource name, e.g. `projects/123456789/locations/global/workloadIdentityPools/github/providers/github-actions`
   - `GOOGLE_PLAY_WIF_SERVICE_ACCOUNT` — the service account's email

`reusable-google-play.yml` runs `google-github-actions/auth@v2` with these, which mints a short-lived token for the job and nothing else — once `id-token: write` is added back per the limitation above.

## Option B (fallback): long-lived JSON key

Simpler to set up, but the key itself is a standing credential sitting in GitHub secrets for as long as it exists.

1. Play Console API access → the service account → Manage keys (in GCP IAM) → create a JSON key.
2. Set `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` to the full JSON content.

You can start on Option B and graduate to Option A later — the deploy script picks whichever is configured automatically (`google.auth.default()` resolves either transparently).

## Config

```yaml
enabled_stores: [google_play]
release_track: internal   # internal | alpha | beta | production | a custom track name
google_play_rollout_fraction: 0.1  # optional, production only — staged rollout
```

`release_track: production` (or `app-store`) also makes the deploy job target the `production` GitHub Environment (see [release-approval.md](release-approval.md)).
