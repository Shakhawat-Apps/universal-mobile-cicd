# Firebase / backend deployment

Optional. Deploys whatever `firebase deploy --only` targets you configure
(Firestore rules/indexes, Storage rules, Cloud Functions, Hosting) as part
of a release — no separate, manually maintained Firebase CI/CD workflow
needed.

## When it runs

`firebase_deploy` runs independently of the Android/iOS builds — it
doesn't need an app build to exist first. It's gated the same way store
deploys are: `deploy_allowed` (deployment_mode is `deploy-only`/`full`
**and** the event isn't a `pull_request`) and `firebase_enabled: true`.
This means:

- **App-only release**: `firebase_enabled: false` (default) — unaffected, nothing Firebase-related runs.
- **Backend-only update**: set `enabled_platforms: []` (or leave stores empty) with `firebase_enabled: true` — the Android/iOS/store jobs simply don't run (nothing to build), Firebase still deploys.
- **Combined app + backend release**: both enabled — they run in parallel within the same workflow run.

## One-time setup

1. The app repo needs a real `firebase.json` (and `.firebaserc`) already committed — this platform deploys what the Firebase CLI is told to deploy, it doesn't generate Firebase config for you. If the app doesn't have one yet, run `firebase init` locally once and commit the result.
2. Create a service account with the Firebase Admin / deploy-relevant IAM roles for the project (Google Cloud Console → IAM, or `gcloud iam service-accounts create`), and generate a JSON key for it.
3. Set the `FIREBASE_SERVICE_ACCOUNT_JSON` secret to the full JSON key content.

This uses a service-account key, not the deprecated `firebase login:ci` token — the Firebase CLI picks up `GOOGLE_APPLICATION_CREDENTIALS` automatically in `--non-interactive` mode.

## Config

```yaml
firebase_enabled: true
firebase_project_id: my-firebase-project        # from .firebaserc
firebase_deploy_targets: "firestore:rules,firestore:indexes,storage"
# firebase_deploy_targets: "functions,hosting"  # or any other --only targets
```

`firebase_project_id` is required when `firebase_enabled` is true — validated at config-load time with a clear error if missing, before any job runs.

## What happens on deploy

`scripts/firebase_deploy.sh`: writes the service-account JSON to a temp file, points `GOOGLE_APPLICATION_CREDENTIALS` at it, runs the exact `firebase-tools` version declared in `toolchain-versions.json` with `deploy --project <id> --only <targets> --non-interactive`, then removes the temp credential file regardless of outcome. It fails before contacting Firebase if the canonical `firebase.json` + `.firebaserc` project mapping is missing or inconsistent.

## Safety

- Never deploys on a `pull_request` — same `deploy_allowed` gate as every store adapter.
- Only deploys the targets you list — `firebase deploy --only <targets>` never touches anything outside that list, so enabling `firestore:rules` doesn't risk redeploying Functions or Hosting you didn't ask for.
- The service-account key is never printed; only removed after use.
