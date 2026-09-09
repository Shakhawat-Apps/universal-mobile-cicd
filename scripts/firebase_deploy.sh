#!/usr/bin/env bash
# Deploys the configured Firebase resources (Firestore rules/indexes,
# Storage rules, Functions, Hosting — whatever --only targets are given)
# using a service-account key, not the deprecated `firebase login:ci`
# token flow. Firebase CLI picks up GOOGLE_APPLICATION_CREDENTIALS
# automatically for --non-interactive deploys.
#
# Required environment variables:
#   FIREBASE_PROJECT_ID            - the Firebase project id
#   FIREBASE_SERVICE_ACCOUNT_JSON  - full JSON content of a service-account key
#   DEPLOY_TARGETS                 - comma-separated --only targets, e.g. "firestore:rules,storage"
#   WORKING_DIRECTORY               - directory containing firebase.json (default: .)
set -euo pipefail

: "${FIREBASE_PROJECT_ID:?FIREBASE_PROJECT_ID is required}"
: "${FIREBASE_SERVICE_ACCOUNT_JSON:?FIREBASE_SERVICE_ACCOUNT_JSON is required}"
: "${DEPLOY_TARGETS:?DEPLOY_TARGETS is required}"
WORKING_DIRECTORY="${WORKING_DIRECTORY:-.}"

if [ ! -f "$WORKING_DIRECTORY/firebase.json" ]; then
  echo "::error::No firebase.json found in $WORKING_DIRECTORY — this app isn't set up for Firebase CLI deploys. Run 'firebase init' locally first, commit firebase.json, then re-run."
  exit 1
fi

CRED_FILE="$(mktemp)"
echo "$FIREBASE_SERVICE_ACCOUNT_JSON" > "$CRED_FILE"
export GOOGLE_APPLICATION_CREDENTIALS="$CRED_FILE"
trap 'rm -f "$CRED_FILE"' EXIT

echo "Deploying Firebase targets [$DEPLOY_TARGETS] to project $FIREBASE_PROJECT_ID..."
(
  cd "$WORKING_DIRECTORY"
  npx --yes firebase-tools@15.29.0 deploy \
    --project "$FIREBASE_PROJECT_ID" \
    --only "$DEPLOY_TARGETS" \
    --non-interactive
)

echo "Firebase deploy complete."
