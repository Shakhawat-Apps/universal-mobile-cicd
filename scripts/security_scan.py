#!/usr/bin/env python3
"""Fail when tracked platform files resemble credentials or private keys."""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
FORBIDDEN_NAMES = {
    "key.properties",
    "GoogleService-Info.plist",
}
FORBIDDEN_SUFFIXES = {".jks", ".keystore", ".p12", ".p8", ".mobileprovision"}
SENSITIVE_NAME_RE = re.compile(r"(?:service-account|credentials?).*\.json$", re.IGNORECASE)
TOKEN_PATTERNS = {
    "private key material": re.compile(
        re.escape("-" * 5 + "BEGIN ") + r"(?:RSA |EC |OPENSSH )?PRIVATE KEY" + re.escape("-" * 5)
    ),
    "GitHub token": re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"),
    "Google API key": re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    "AWS access key": re.compile(r"AKIA[0-9A-Z]{16}"),
}


def tracked_files() -> list[pathlib.Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True
    )
    return [ROOT / item.decode() for item in result.stdout.split(b"\0") if item]


def main() -> int:
    findings: list[str] = []
    for path in tracked_files():
        relative = path.relative_to(ROOT).as_posix()
        if path.name in FORBIDDEN_NAMES or path.suffix.lower() in FORBIDDEN_SUFFIXES:
            findings.append(f"tracked credential filename: {relative}")
        if SENSITIVE_NAME_RE.search(path.name):
            findings.append(f"tracked credential-like JSON filename: {relative}")
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for label, pattern in TOKEN_PATTERNS.items():
            if pattern.search(text):
                findings.append(f"{label} found in {relative}")

    ignore_text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for required in ("credentials/", "*.jks", "*.p12", "*.p8", "*.mobileprovision", "key.properties"):
        if required not in ignore_text:
            findings.append(f".gitignore does not protect {required}")

    if findings:
        for finding in findings:
            print(f"::error::{finding}")
        return 1
    print("Security scan passed: no tracked credential files, private keys, or recognized token values.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
