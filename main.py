"""
CLI entry point for deployment validation.

Usage:
    python main.py --version 2.4.1                # validate all deployments in config.yaml
    python main.py --deployment MyApp --version 2.4.1   # validate one deployment
    python main.py --config custom_config.yaml --version 2.4.1
    python main.py --list                          # show configured deployment names

Exit code is 0 if all checked deployments passed, 1 otherwise.
"""

import argparse
import sys

import yaml

from validator import validate_deployment, format_report


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a deployment: checks logs and Apps folder.")
    parser.add_argument("--config", default="config.yaml", help="Path to config file (default: config.yaml)")
    parser.add_argument("--deployment", help="Name of a single deployment to check (default: all in config)")
    parser.add_argument("--version", help="Version number to look for under the Apps folder")
    parser.add_argument("--list", action="store_true", help="List configured deployment names and exit")
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except FileNotFoundError:
        print(f"Config file not found: {args.config}")
        print("Copy config.example.yaml to config.yaml and fill in your server paths.")
        return 1

    deployments = config.get("deployments", [])

    if args.list:
        for d in deployments:
            print(d["name"])
        return 0

    if args.deployment:
        deployments = [d for d in deployments if d["name"] == args.deployment]
        if not deployments:
            print(f"No deployment named '{args.deployment}' found in {args.config}")
            return 1

    if not deployments:
        print(f"No deployments configured in {args.config}")
        return 1

    results = [validate_deployment(d, version=args.version) for d in deployments]

    print(format_report(results))

    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
