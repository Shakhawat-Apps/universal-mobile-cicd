#!/usr/bin/env bash
# Uploads a signed IPA to App Store Connect using the App Store Connect
# API key (the modern, non-legacy Apple auth path — no Apple ID or
# app-specific password involved). This covers both TestFlight builds
# and the build-upload step of an App Store release; a human still
# performs the final "Submit for Review" action in App Store Connect
# unless AUTO_SUBMIT_FOR_REVIEW=true (see docs/appstore.md for what that
# additional flag does and why it's opt-in).
#
# Required environment variables:
#   ASC_KEY_ID           - App Store Connect API key id
#   ASC_ISSUER_ID        - App Store Connect API issuer id
#   ASC_KEY_CONTENT_BASE64 - base64-encoded .p8 private key content
#   IPA_PATH              - path to the signed .ipa to upload
set -euo pipefail

: "${ASC_KEY_ID:?ASC_KEY_ID is required}"
: "${ASC_ISSUER_ID:?ASC_ISSUER_ID is required}"
: "${ASC_KEY_CONTENT_BASE64:?ASC_KEY_CONTENT_BASE64 is required}"
: "${IPA_PATH:?IPA_PATH is required}"

if [ ! -f "$IPA_PATH" ]; then
  echo "::error::IPA not found at $IPA_PATH"
  exit 1
fi

KEY_DIR="$HOME/.appstoreconnect/private_keys"
mkdir -p "$KEY_DIR"
KEY_FILE="$KEY_DIR/AuthKey_${ASC_KEY_ID}.p8"
echo "$ASC_KEY_CONTENT_BASE64" | base64 --decode > "$KEY_FILE"
chmod 600 "$KEY_FILE"
trap 'rm -f "$KEY_FILE"' EXIT

echo "Uploading $IPA_PATH to App Store Connect..."
xcrun altool --upload-app \
  --type ios \
  --file "$IPA_PATH" \
  --apiKey "$ASC_KEY_ID" \
  --apiIssuer "$ASC_ISSUER_ID"

echo "Upload accepted by App Store Connect. Processing (including TestFlight availability) happens asynchronously on Apple's side — check App Store Connect for status."
