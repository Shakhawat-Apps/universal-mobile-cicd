#!/usr/bin/env python3
"""
Deploys an Android APK to the Amazon Appstore via the official App
Submission API (developer.amazon.com/docs/app-submission-api).

Flow (confirmed against Amazon's published docs, 2026):
  1. POST https://api.amazon.com/auth/o2/token           (LWA client_credentials -> access token)
  2. POST /v1/applications/{appId}/edits                  (create an edit)
  3. POST /v1/applications/{appId}/edits/{editId}/apks/upload   (upload the binary)
  4. GET  /v1/applications/{appId}/edits                  (re-read the edit to capture its ETag)
  5. POST /v1/applications/{appId}/edits/{editId}/commit   (submit the edit; requires If-Match: <ETag>)

Required environment variables:
  AMAZON_CLIENT_ID, AMAZON_CLIENT_SECRET  - Login with Amazon (LWA) security profile credentials
  AMAZON_APP_ID                           - the app's Amazon Appstore application id
  APK_PATH                                - path to the APK to upload
"""
from __future__ import annotations

import os
import sys
import urllib.request
import urllib.error
import urllib.parse
import json

LWA_TOKEN_URL = "https://api.amazon.com/auth/o2/token"
API_BASE = "https://developer.amazon.com/api/appstore/v1"


def fail(message: str) -> None:
    print(f"::error::{message}")
    sys.exit(1)


def get_access_token(client_id: str, client_secret: str) -> str:
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "appstore::apps:readwrite",
        }
    ).encode()
    req = urllib.request.Request(
        LWA_TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        data = json.loads(resp.read())
    return data["access_token"]


def api_request(method: str, path: str, token: str, extra_headers: dict | None = None, data: bytes | None = None):
    req = urllib.request.Request(f"{API_BASE}{path}", data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    for k, v in (extra_headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req) as resp:
            headers = dict(resp.headers)
            body = resp.read()
            return resp.status, headers, (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        fail(f"Amazon Appstore API call {method} {path} failed: HTTP {e.code} — {e.read().decode(errors='replace')}")


def main() -> int:
    client_id = os.environ.get("AMAZON_CLIENT_ID", "")
    client_secret = os.environ.get("AMAZON_CLIENT_SECRET", "")
    app_id = os.environ.get("AMAZON_APP_ID", "")
    apk_path = os.environ.get("APK_PATH", "")

    if not all([client_id, client_secret, app_id, apk_path]):
        fail("AMAZON_CLIENT_ID, AMAZON_CLIENT_SECRET, AMAZON_APP_ID, and APK_PATH must all be set")
    if not os.path.isfile(apk_path):
        fail(f"APK not found at {apk_path}")

    print("Authenticating with Login with Amazon...")
    token = get_access_token(client_id, client_secret)

    print(f"Creating edit for application {app_id}...")
    status, _, edit = api_request("POST", f"/applications/{app_id}/edits", token)
    edit_id = edit.get("id")
    if not edit_id:
        fail(f"Amazon API did not return an edit id: {edit}")
    print(f"Edit created: {edit_id} (status {status})")

    print(f"Uploading {apk_path}...")
    with open(apk_path, "rb") as f:
        apk_bytes = f.read()
    status, _, upload_result = api_request(
        "POST",
        f"/applications/{app_id}/edits/{edit_id}/apks/upload",
        token,
        extra_headers={
            "Content-Type": "application/octet-stream",
            "fileName": os.path.basename(apk_path),
        },
        data=apk_bytes,
    )
    print(f"Upload accepted (status {status}): {upload_result}")

    print("Re-reading edit to capture ETag...")
    status, headers, _ = api_request("GET", f"/applications/{app_id}/edits", token)
    etag = headers.get("ETag") or headers.get("Etag")
    if not etag:
        fail("Amazon API response did not include an ETag header required to commit the edit")

    print(f"Committing edit {edit_id} (submitting for review)...")
    status, _, commit_result = api_request(
        "POST",
        f"/applications/{app_id}/edits/{edit_id}/commit",
        token,
        extra_headers={"If-Match": etag},
    )
    print(f"Edit committed (status {status}): {commit_result}")
    print("Amazon Appstore submission complete — the build is now in Amazon's review queue.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
