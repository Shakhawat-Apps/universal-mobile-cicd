#!/usr/bin/env python3
"""
Local structural validator for this repo's reusable-workflow call graph.
Cross-checks every `uses: Shakhawat-Apps/universal-mobile-cicd/.github/workflows/X.yml@ref`
call site in .github/workflows/*.yml against X.yml's own declared
`on.workflow_call.inputs`/`secrets`:

  - every `with:` key at the call site must be a declared input on the target
  - every `required: true` input on the target must be supplied at the call site
  - every composite action `uses: .../actions/Y@ref` call is checked the same way
    against Y/action.yml's `inputs:`

This catches typos and drift between a caller and its target that YAML
syntax validation alone cannot — e.g. renaming an input in one file and
forgetting the other. Exits non-zero on any mismatch.
"""
from __future__ import annotations

import glob
import os
import re
import sys

import yaml

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")
OWNER_REPO = "Shakhawat-Apps/universal-mobile-cicd"


def load_yaml(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def target_path_for_uses(uses: str) -> str | None:
    """Map a `uses:` value referencing this same repo to a local file path."""
    prefix = f"{OWNER_REPO}/"
    if not uses.startswith(prefix):
        return None
    rest = uses[len(prefix):]
    path_part, _, _ref = rest.partition("@")
    if path_part.startswith(".github/workflows/"):
        return os.path.join(REPO_ROOT, path_part)
    # composite action: actions/<name> -> actions/<name>/action.yml
    candidate = os.path.join(REPO_ROOT, path_part, "action.yml")
    if os.path.isfile(candidate):
        return candidate
    return None


def find_call_sites(doc: dict) -> list[tuple[str, dict, bool]]:
    """Returns (uses_value, with_dict, is_workflow_call) for every uses: found
    in jobs (workflow-level calls) and steps (composite-action calls)."""
    sites = []
    jobs = doc.get("jobs") or {}
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        if "uses" in job:
            sites.append((job["uses"], job.get("with") or {}, True))
        for step in job.get("steps") or []:
            if isinstance(step, dict) and "uses" in step:
                sites.append((step["uses"], step.get("with") or {}, False))
    return sites


def declared_inputs(target_doc: dict, is_workflow_call: bool) -> dict:
    if is_workflow_call:
        # PyYAML's default (YAML 1.1) resolver parses the bare `on:` key as
        # the boolean True, not the string "on" — a well-known gotcha when
        # parsing GitHub Actions workflow files. Check both.
        on_block = target_doc.get("on")
        if on_block is None:
            on_block = target_doc.get(True)
        return ((on_block or {}).get("workflow_call") or {}).get("inputs") or {}
    return target_doc.get("inputs") or {}


def main() -> int:
    errors: list[str] = []
    workflow_files = sorted(glob.glob(os.path.join(REPO_ROOT, ".github/workflows/*.yml")))

    for wf_path in workflow_files:
        doc = load_yaml(wf_path)
        rel = os.path.relpath(wf_path, REPO_ROOT)
        for uses, with_args, is_wc in find_call_sites(doc):
            target = target_path_for_uses(uses)
            if target is None:
                continue  # external action (actions/checkout, etc.) - not ours to validate
            if not os.path.isfile(target):
                errors.append(f"{rel}: uses '{uses}' but target file not found: {target}")
                continue
            target_doc = load_yaml(target)
            inputs = declared_inputs(target_doc, is_wc)

            for key in with_args:
                if key not in inputs:
                    errors.append(
                        f"{rel}: passes with.{key} to {os.path.relpath(target, REPO_ROOT)}, "
                        f"which does not declare an input named '{key}'"
                    )

            for name, spec in inputs.items():
                if isinstance(spec, dict) and spec.get("required") is True and name not in with_args:
                    errors.append(
                        f"{rel}: {os.path.relpath(target, REPO_ROOT)} requires input '{name}' "
                        f"but the call site does not supply it"
                    )

    if errors:
        for e in errors:
            print(f"::error::{e}")
        print(f"\n{len(errors)} workflow-graph mismatch(es) found.")
        return 1

    print("Workflow call graph is internally consistent: every with: key matches a declared "
          "input, and every required input is supplied.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
