#!/usr/bin/env python3
"""
Deploys an Android AAB to Google Play via the Play Developer API
(androidpublisher v3).

Auth is credential-agnostic on purpose: it calls google.auth.default(),
which transparently picks up EITHER short-lived Workload Identity
Federation credentials (when the calling workflow ran
google-github-actions/auth and exported GOOGLE_APPLICATION_CREDENTIALS
to the WIF-minted credential file) OR a classic long-lived service
account JSON key (when GOOGLE_APPLICATION_CREDENTIALS points at a file
decoded from GOOGLE_PLAY_SERVICE_ACCOUNT_JSON). The calling workflow
decides which path was configured; this script doesn't need to know.

Flow: create an edit -> upload the AAB as a new "bundle" -> assign it to
the requested track -> commit the edit.

Required environment variables:
  GOOGLE_APPLICATION_CREDENTIALS  - path to a credential file (WIF-minted or a static JSON key)
  ANDROID_APPLICATION_ID          - Play package name (e.g. com.quransphere.quran)
  AAB_PATH                        - path to the .aab to upload
  RELEASE_TRACK                   - internal | alpha | beta | production (or a configured custom track)
Optional:
  ROLLOUT_FRACTION                - 0 < fraction <= 1 for staged production rollouts (default: full rollout)
"""
from __future__ import annotations

import os
import sys

try:
    import google.auth
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    from googleapiclient.errors import HttpError
except ImportError:
    print(
        "::error::google-api-python-client / google-auth are not installed. "
        "The calling workflow must `pip install google-api-python-client google-auth` before this script runs."
    )
    sys.exit(1)

SCOPES = ["https://www.googleapis.com/auth/androidpublisher"]


def fail(message: str) -> None:
    print(f"::error::{message}")
    sys.exit(1)


def main() -> int:
    package_name = os.environ.get("ANDROID_APPLICATION_ID", "")
    aab_path = os.environ.get("AAB_PATH", "")
    track = os.environ.get("RELEASE_TRACK", "")
    rollout_fraction = os.environ.get("ROLLOUT_FRACTION", "")

    if not all([package_name, aab_path, track]):
        fail("ANDROID_APPLICATION_ID, AAB_PATH, and RELEASE_TRACK must all be set")
    if not os.path.isfile(aab_path):
        fail(f"AAB not found at {aab_path}")

    try:
        credentials, _ = google.auth.default(scopes=SCOPES)
    except Exception as e:  # noqa: BLE001 - surface auth misconfiguration clearly
        fail(
            "Failed to resolve Google credentials via google.auth.default(). "
            "Check that either Workload Identity Federation auth ran first, or "
            f"GOOGLE_APPLICATION_CREDENTIALS points at a valid service account key file. Details: {e}"
        )

    service = build("androidpublisher", "v3", credentials=credentials)
    edits = service.edits()

    print(f"Creating edit for {package_name}...")
    edit = edits.insert(packageName=package_name, body={}).execute()
    edit_id = edit["id"]
    print(f"Edit created: {edit_id}")

    try:
        print(f"Uploading {aab_path}...")
        media = MediaFileUpload(aab_path, mimetype="application/octet-stream", resumable=True)
        bundle = edits.bundles().upload(
            packageName=package_name, editId=edit_id, media_body=media
        ).execute()
        version_code = bundle["versionCode"]
        print(f"Uploaded. versionCode={version_code}")

        track_body = {"releases": [{"versionCodes": [str(version_code)], "status": "completed"}]}
        if rollout_fraction:
            track_body["releases"][0]["status"] = "inProgress"
            track_body["releases"][0]["userFraction"] = float(rollout_fraction)

        print(f"Assigning versionCode {version_code} to track '{track}'...")
        edits.tracks().update(
            packageName=package_name, editId=edit_id, track=track, body=track_body
        ).execute()

        print(f"Committing edit {edit_id}...")
        edits.commit(packageName=package_name, editId=edit_id).execute()
    except HttpError as e:
        body = (e.content or b"").decode(errors="replace").lower()
        try:
            edits.delete(packageName=package_name, editId=edit_id).execute()
        except HttpError:
            pass
        if "already been used" in body or ("version code" in body and "already" in body):
            # Idempotency: this is what a rerun after a prior successful
            # upload (or a duplicate trigger) looks like from Google's
            # side — the versionCode baked into this AAB was already
            # published. Report it as what it is, not a generic HttpError.
            fail(
                "Google Play rejected this upload because its versionCode has already been "
                "published for this app — this looks like a rerun after a prior successful "
                "upload, not a new failure. If you intended to publish a NEW build, bump the "
                "build number (pubspec.yaml, or version_strategy: run_number) and re-run."
            )
        print(f"::error::Google Play API error (edit deleted to avoid leaving it dangling): {e}")
        sys.exit(1)

    print(f"Google Play deployment complete — versionCode {version_code} is live on track '{track}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
