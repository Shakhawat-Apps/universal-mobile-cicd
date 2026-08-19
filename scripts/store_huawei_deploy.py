#!/usr/bin/env python3
"""
Deploys an Android APK/AAB to Huawei AppGallery via the AppGallery Connect
(AGC) Publish API v2.

Flow, confirmed base URLs/token+upload-url endpoints against Huawei's
public documentation (2026):
  1. POST https://connect-api.cloud.huawei.com/api/oauth2/v1/token
       (client_credentials grant_type, client_id, client_secret -> access token)
  2. GET  https://connect-api.cloud.huawei.com/api/publish/v2/upload-url
       ?appId=...&suffix=aab&releaseType=1     (client_id + Bearer token headers)
       -> { uploadUrl, authCode }
  3. POST <uploadUrl>                            (multipart file upload, authCode as form field)
  4. PUT  https://connect-api.cloud.huawei.com/api/publish/v2/app-file-info
       (attach the newly uploaded file's fileDestUrl to the app's latest package)
  5. POST https://connect-api.cloud.huawei.com/api/publish/v2/app-submit
       (submit the app for release)

CAVEAT (disclosed, not guessed as fact): steps 4 and 5's exact request
bodies are implemented per Huawei's widely-documented Publish API v2
shape, but could not be independently re-verified against a live Huawei
account from this environment — Huawei's own doc portal is a JS SPA that
tooling here cannot render. Before the first real deployment, dry-run
this script against a Huawei sandbox/test app and reconcile against
https://developer.huawei.com/consumer/en/doc/distribution/app/agc-help-appdev-0000001111931713
if any step 4/5 field name has changed.

Required environment variables:
  HUAWEI_CLIENT_ID, HUAWEI_CLIENT_SECRET  - AppGallery Connect API client credentials
  HUAWEI_APP_ID                           - the app's AGC application id
  AAB_PATH or APK_PATH                    - path to the binary to upload
"""
from __future__ import annotations

import os
import sys
import json
import mimetypes
import uuid
import urllib.request
import urllib.error
import urllib.parse

TOKEN_URL = "https://connect-api.cloud.huawei.com/api/oauth2/v1/token"
API_BASE = "https://connect-api.cloud.huawei.com/api/publish/v2"


def fail(message: str) -> None:
    print(f"::error::{message}")
    sys.exit(1)


def get_access_token(client_id: str, client_secret: str) -> str:
    body = json.dumps(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode()
    req = urllib.request.Request(
        TOKEN_URL, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        fail(f"Huawei OAuth2 token request failed: HTTP {e.code} — {e.read().decode(errors='replace')}")
    token = data.get("access_token")
    if not token:
        fail(f"Huawei token response did not contain access_token: {data}")
    return token


def agc_get(path: str, token: str, client_id: str, params: dict) -> dict:
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, method="GET")
    req.add_header("client_id", client_id)
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        fail(f"Huawei AGC GET {path} failed: HTTP {e.code} — {e.read().decode(errors='replace')}")


def agc_post_json(path: str, token: str, client_id: str, payload: dict) -> dict:
    url = f"{API_BASE}{path}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST")
    req.add_header("client_id", client_id)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        fail(f"Huawei AGC POST {path} failed: HTTP {e.code} — {e.read().decode(errors='replace')}")


def upload_file(upload_url: str, auth_code: str, file_path: str) -> str:
    boundary = uuid.uuid4().hex
    filename = os.path.basename(file_path)
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    with open(file_path, "rb") as f:
        file_bytes = f.read()

    parts = []
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(b'Content-Disposition: form-data; name="authCode"\r\n\r\n')
    parts.append(f"{auth_code}\r\n".encode())
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode())
    parts.append(f"Content-Type: {content_type}\r\n\r\n".encode())
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)

    req = urllib.request.Request(upload_url, data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        fail(f"Huawei binary upload failed: HTTP {e.code} — {e.read().decode(errors='replace')}")

    file_info_list = result.get("result", {}).get("UploadFileRsp", {}).get("fileInfoList", [])
    if not file_info_list:
        fail(f"Huawei upload response did not contain fileInfoList: {result}")
    return file_info_list[0]["fileDestUlr"]


def main() -> int:
    client_id = os.environ.get("HUAWEI_CLIENT_ID", "")
    client_secret = os.environ.get("HUAWEI_CLIENT_SECRET", "")
    app_id = os.environ.get("HUAWEI_APP_ID", "")
    binary_path = os.environ.get("AAB_PATH") or os.environ.get("APK_PATH", "")

    if not all([client_id, client_secret, app_id, binary_path]):
        fail("HUAWEI_CLIENT_ID, HUAWEI_CLIENT_SECRET, HUAWEI_APP_ID, and AAB_PATH/APK_PATH must all be set")
    if not os.path.isfile(binary_path):
        fail(f"Binary not found at {binary_path}")

    suffix = "aab" if binary_path.endswith(".aab") else "apk"

    print("Authenticating with AppGallery Connect...")
    token = get_access_token(client_id, client_secret)

    print("Requesting upload URL...")
    upload_info = agc_get(
        "/upload-url", token, client_id, {"appId": app_id, "suffix": suffix, "releaseType": 1}
    )
    upload_url_info = upload_info.get("uploadUrl") and upload_info
    if not upload_url_info:
        fail(f"Huawei upload-url response missing uploadUrl: {upload_info}")
    upload_url = upload_info["uploadUrl"]
    auth_code = upload_info["authCode"]

    print(f"Uploading {binary_path}...")
    file_dest_url = upload_file(upload_url, auth_code, binary_path)
    print(f"Uploaded. fileDestUlr={file_dest_url}")

    print("Attaching binary to app package...")
    agc_put_result = agc_post_json(
        "/app-file-info",
        token,
        client_id,
        {
            "appId": app_id,
            "fileType": 5,
            "files": [{"fileDestUlr": file_dest_url, "fileName": os.path.basename(binary_path)}],
        },
    )
    print(f"app-file-info result: {agc_put_result}")

    print("Submitting app for release...")
    submit_result = agc_post_json("/app-submit", token, client_id, {"appId": app_id})
    print(f"app-submit result: {submit_result}")
    print("Huawei AppGallery submission complete — the build is now in Huawei's review queue.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
