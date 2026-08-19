#!/usr/bin/env bash
# Fails clearly, listing exactly which named secrets are missing, instead of
# letting a build/deploy job silently skip or crash deep inside a store SDK
# with an opaque auth error.
#
# Usage: validate_secrets.sh <store label> <mode: all|any> <name1>:<present1> [<name2>:<present2> ...]
#   present values must be the literal strings "true" or "false".
#
# mode=all  -> every listed secret must be present.
# mode=any  -> at least one listed secret must be present (used for
#              stores that support more than one auth method, e.g.
#              Google Play WIF-or-JSON-key).
set -euo pipefail

store_label="$1"
mode="$2"
shift 2

missing=()
present_count=0

for pair in "$@"; do
  name="${pair%%:*}"
  present="${pair##*:}"
  if [ "$present" = "true" ]; then
    present_count=$((present_count + 1))
  else
    missing+=("$name")
  fi
done

fail() {
  echo "::error::${store_label} deployment is enabled but required secrets are not configured."
  echo "::error::Missing: ${missing[*]}"
  echo ""
  echo "Configure these under: repository (or environment) Settings -> Secrets and variables -> Actions."
  echo "See docs/${DOC_SLUG:-secrets-and-environments}.md in universal-mobile-cicd for exact setup steps."
  exit 1
}

if [ "$mode" = "all" ]; then
  if [ "${#missing[@]}" -gt 0 ]; then
    fail
  fi
elif [ "$mode" = "any" ]; then
  if [ "$present_count" -eq 0 ]; then
    fail
  fi
else
  echo "::error::validate_secrets.sh: unknown mode '$mode' (expected 'all' or 'any')"
  exit 1
fi

echo "${store_label}: required secrets present."
