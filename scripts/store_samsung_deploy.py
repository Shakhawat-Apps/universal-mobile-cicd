#!/usr/bin/env python3
"""
Deploys an Android APK/AAB to the Samsung Galaxy Store via the Galaxy
Store Seller (Developer) API.

CONFIRMED against Samsung's published docs (2026):
  - All calls go to https://devapi.samsungapps.com/
  - Auth is OAuth2 server-to-server: sign a JSON Web Token with your
    Seller Portal service-account private key, then POST it to
    /auth/accessToken to receive a short-lived access token used as a
    Bearer token on every subsequent call.

NOT independently re-verifiable from this environment (Samsung's doc
portal did not yield the exact JWT claim names or the precise upload/
release endpoint paths to automated fetching here): the JWT claim names
below (iss/iat/exp) and the /seller/... endpoint paths are implemented
per the commonly-documented Seller API v2 shape. Before the first real
deployment, confirm both against your Seller Portal > Assistance > API
Service documentation (the exact paths are versioned per account/region)
and adjust ACCESS_TOKEN_PATH / CREATE_UPLOAD_SESSION_PATH /
UPDATE_BINARY_PATH / SUBMIT_PATH below if they differ.

Required environment variables:
  SAMSUNG_SERVICE_ACCOUNT_ID           - service account id from Seller Portal
  SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY  - PEM private key generated alongside it
  SAMSUNG_SELLER_ID                    - Seller Portal seller id
  SAMSUNG_APP_ID                       - the app's Galaxy Store application id
  BINARY_PATH                          - path to the APK/AAB to upload

Requires the `PyJWT` and `cryptography` packages (installed by the
calling workflow before this script runs).
"""
from __future__ import annotations

import os
import sys
import time
import json
import urllib.request
import urllib.error

import jwt  # PyJWT

BASE_URL = "https://devapi.samsungapps.com"
ACCESS_TOKEN_PATH = "/auth/accessToken"
CREATE_UPLOAD_SESSION_PATH = "/seller/createUploadSessionId"
FILE_UPLOAD_PATH = "/seller/fileUpload"
UPDATE_BINARY_PATH = "/seller/contentUpdate"
SUBMIT_PATH = "/seller/contentSubmit"


def fail(message: str) -> None:
    print(f"::error::{message}")
    sys.exit(1)


def build_jwt(service_account_id: str, private_key_pem: str) -> str:
    now = int(time.time())
    payload = {
        "iss": service_account_id,
        "iat": now,
        "exp": now + 60 * 5,
    }
    return jwt.encode(payload, private_key_pem, algorithm="RS256")


def get_access_token(service_account_id: str, private_key_pem: str) -> str:
    signed_jwt = build_jwt(service_account_id, private_key_pem)
    req = urllib.request.Request(
        f"{BASE_URL}{ACCESS_TOKEN_PATH}",
        data=json.dumps({"grant_type": "refresh_token", "refresh_token": signed_jwt}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        fail(
            "Samsung accessToken request failed: HTTP "
            f"{e.code} — {e.read().decode(errors='replace')}. "
            "If this is a 4xx, the JWT claims or endpoint path likely need "
            "reconciling against your Seller Portal API docs (see module docstring)."
        )
    token = data.get("createdItem", {}).get("accessToken") or data.get("access_token")
    if not token:
        fail(f"Samsung accessToken response did not contain a token: {data}")
    return token


def api_post(path: str, token: str, seller_id: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "service_account_id": seller_id,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        fail(f"Samsung Seller API {path} failed: HTTP {e.code} — {e.read().decode(errors='replace')}")


def main() -> int:
    service_account_id = os.environ.get("SAMSUNG_SERVICE_ACCOUNT_ID", "")
    private_key = os.environ.get("SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY", "")
    seller_id = os.environ.get("SAMSUNG_SELLER_ID", "")
    app_id = os.environ.get("SAMSUNG_APP_ID", "")
    binary_path = os.environ.get("BINARY_PATH", "")

    if not all([service_account_id, private_key, seller_id, app_id, binary_path]):
        fail(
            "SAMSUNG_SERVICE_ACCOUNT_ID, SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY, "
            "SAMSUNG_SELLER_ID, SAMSUNG_APP_ID, and BINARY_PATH must all be set"
        )
    if not os.path.isfile(binary_path):
        fail(f"Binary not found at {binary_path}")

    print("Authenticating with Galaxy Store Seller API...")
    token = get_access_token(service_account_id, private_key)

    print("Creating upload session...")
    session = api_post(CREATE_UPLOAD_SESSION_PATH, token, seller_id, {"appId": app_id})
    session_id = session.get("createdItem", {}).get("sessionId") or session.get("sessionId")
    if not session_id:
        fail(f"Samsung createUploadSessionId response did not contain a sessionId: {session}")

    print(f"Uploading {binary_path}...")
    boundary = "----samsungGalaxyStoreUpload"
    with open(binary_path, "rb") as f:
        file_bytes = f.read()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{os.path.basename(binary_path)}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + file_bytes + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{BASE_URL}{FILE_UPLOAD_PATH}?sessionId={session_id}",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {token}",
            "service_account_id": seller_id,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            upload_result = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        fail(f"Samsung file upload failed: HTTP {e.code} — {e.read().decode(errors='replace')}")
    print(f"Upload result: {upload_result}")

    print("Updating app content with the new binary...")
    update_result = api_post(
        UPDATE_BINARY_PATH, token, seller_id, {"appId": app_id, "sessionId": session_id}
    )
    print(f"Content update result: {update_result}")

    print("Submitting app for review...")
    submit_result = api_post(SUBMIT_PATH, token, seller_id, {"appId": app_id})
    print(f"Submit result: {submit_result}")
    print("Samsung Galaxy Store submission complete — the build is now in Samsung's review queue.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
