#!/usr/bin/env python3
"""Validate the small per-app caller workflow used by the bootstrap."""
from __future__ import annotations

import argparse
import sys

import yaml


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("workflow_path")
    parser.add_argument("--default-branch", required=True)
    parser.add_argument("--expected-uses", required=True)
    args = parser.parse_args()

    try:
        with open(args.workflow_path, "r", encoding="utf-8") as handle:
            # BaseLoader keeps GitHub's bare `on` key as the string "on".
            document = yaml.load(handle, Loader=yaml.BaseLoader)
    except (OSError, yaml.YAMLError) as exc:
        print(f"::error::{args.workflow_path}: invalid workflow YAML: {exc}")
        return 1

    errors: list[str] = []
    if not isinstance(document, dict):
        errors.append("workflow must contain a YAML mapping at the top level")
        document = {}

    on_block = document.get("on")
    if not isinstance(on_block, dict):
        errors.append("workflow must define an 'on' mapping")
        on_block = {}
    push = on_block.get("push")
    branches = push.get("branches") if isinstance(push, dict) else None
    if not isinstance(branches, list) or args.default_branch not in branches:
        errors.append(
            f"push.branches must include the actual default branch {args.default_branch!r}"
        )
    if "workflow_dispatch" not in on_block:
        errors.append("workflow_dispatch trigger is required")

    jobs = document.get("jobs")
    pipeline = jobs.get("pipeline") if isinstance(jobs, dict) else None
    actual_uses = pipeline.get("uses") if isinstance(pipeline, dict) else None
    if actual_uses != args.expected_uses:
        errors.append(
            f"jobs.pipeline.uses must be {args.expected_uses!r}, got {actual_uses!r}"
        )
    if not isinstance(pipeline, dict) or pipeline.get("secrets") != "inherit":
        errors.append("jobs.pipeline.secrets must be 'inherit'")

    if errors:
        for error in errors:
            print(f"::error::{args.workflow_path}: {error}")
        return 1
    print(f"{args.workflow_path} is a valid caller for {args.default_branch}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
