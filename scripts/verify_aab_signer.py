#!/usr/bin/env python3
"""Cryptographically verify an Android App Bundle's signing certificate."""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys


FINGERPRINT_RE = re.compile(r"\bSHA256:\s*((?:[0-9A-Fa-f]{2}:){31}[0-9A-Fa-f]{2})\b")


def normalize(value: str) -> str:
    return value.replace(":", "").strip().upper()


def colonized(value: str) -> str:
    compact = normalize(value)
    if not re.fullmatch(r"[0-9A-F]{64}", compact):
        raise ValueError("fingerprint must contain exactly 32 SHA-256 bytes")
    return ":".join(compact[index : index + 2] for index in range(0, 64, 2))


def fail(message: str) -> int:
    print(f"::error::{message}")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("aab")
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--debug-sha256", required=True)
    parser.add_argument("--report")
    args = parser.parse_args()

    if not os.path.isfile(args.aab):
        return fail(f"AAB not found: {args.aab}")
    if not shutil.which("jarsigner") or not shutil.which("keytool"):
        return fail("jarsigner and keytool are required for AAB signature verification")
    try:
        expected = colonized(args.expected_sha256)
        debug = colonized(args.debug_sha256)
    except ValueError as exc:
        return fail(str(exc))
    if normalize(expected) == normalize(debug):
        return fail("the supplied release certificate is the Android debug certificate")

    verify = subprocess.run(
        ["jarsigner", "-verify", "-verbose", "-certs", args.aab],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if verify.returncode != 0 or "jar verified." not in verify.stdout.lower():
        return fail("AAB JAR signature verification failed")

    certificate = subprocess.run(
        ["keytool", "-printcert", "-jarfile", args.aab],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if certificate.returncode != 0:
        return fail("keytool could not read a signer certificate from the AAB")
    if re.search(r"^\s*Owner:.*\bCN=Android Debug(?:,|$)", certificate.stdout, re.MULTILINE):
        return fail("the AAB signer identifies itself as an Android Debug certificate")
    fingerprints = FINGERPRINT_RE.findall(certificate.stdout)
    if not fingerprints:
        return fail("the AAB contains no readable SHA-256 signer certificate fingerprint")

    actual = colonized(fingerprints[0])
    if normalize(actual) != normalize(expected):
        return fail(
            f"AAB signer mismatch: actual SHA-256 {actual} does not match expected {expected}"
        )
    if normalize(actual) == normalize(debug):
        return fail(f"AAB is signed by the Android debug certificate {debug}")

    lines = [
        "AAB JAR signature: VERIFIED",
        f"AAB signer SHA-256: {actual}",
        f"Expected release SHA-256: {expected}",
        f"Android debug SHA-256: {debug}",
        "Release signer matches expected: YES",
        "Release signer differs from Android debug: YES",
    ]
    if args.report:
        with open(args.report, "w", encoding="utf-8", newline="\n") as report:
            report.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
