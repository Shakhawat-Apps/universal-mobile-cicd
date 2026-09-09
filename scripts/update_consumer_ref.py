#!/usr/bin/env python3
"""Safely update one consumer caller to an immutable platform release ref."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys


DEFAULT_REPO = "Shakhawat-Apps/universal-mobile-cicd"
IMMUTABLE_REF = re.compile(r"(?:v\d+\.\d+\.\d+|[0-9a-f]{40})$")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("workflow", type=Path)
    parser.add_argument("ref", help="immutable vX.Y.Z tag or 40-character commit SHA")
    parser.add_argument("--platform-repo", default=DEFAULT_REPO)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not IMMUTABLE_REF.fullmatch(args.ref):
        print("::error::ref must be an immutable vX.Y.Z tag or a full 40-character commit SHA")
        return 1
    if not args.workflow.is_file():
        print(f"::error::workflow not found: {args.workflow}")
        return 1

    text = args.workflow.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"(?m)^(\s*uses:\s*{re.escape(args.platform_repo)}/\.github/workflows/mobile-pipeline\.yml@)([^\s#]+)(\s*(?:#.*)?)$"
    )
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        print(f"::error::expected exactly one canonical platform uses line, found {len(matches)}")
        return 1
    old_ref = matches[0].group(2)
    updated = pattern.sub(lambda match: match.group(1) + args.ref + match.group(3), text)
    print(f"consumer platform ref: {old_ref} -> {args.ref}")
    if not args.dry_run and updated != text:
        temporary = args.workflow.with_suffix(args.workflow.suffix + ".tmp")
        temporary.write_text(updated, encoding="utf-8")
        temporary.replace(args.workflow)
    return 0


if __name__ == "__main__":
    sys.exit(main())
