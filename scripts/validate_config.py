#!/usr/bin/env python3
"""
Local pre-push validator for an app's .github/cicd.yml against
schemas/app-cicd.schema.json. Not part of the runtime pipeline (which does
its own semantic validation in load_config.py) — this is for a developer
to run locally before committing:

    pip install pyyaml jsonschema
    python scripts/validate_config.py path/to/.github/cicd.yml
"""
from __future__ import annotations

import json
import os
import sys

import yaml

try:
    import jsonschema
except ImportError:
    print("Install jsonschema first: pip install jsonschema")
    sys.exit(1)


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: validate_config.py path/to/cicd.yml")
        return 2

    config_path = sys.argv[1]
    schema_path = os.path.join(os.path.dirname(__file__), "..", "schemas", "app-cicd.schema.json")

    with open(schema_path, "r", encoding="utf-8") as f:
        schema = json.load(f)
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    validator = jsonschema.Draft7Validator(schema)
    errors = sorted(validator.iter_errors(config), key=lambda e: e.path)
    if errors:
        for e in errors:
            path = "/".join(str(p) for p in e.path) or "(root)"
            print(f"::error::{config_path}: {path}: {e.message}")
        return 1

    print(f"{config_path} is valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
