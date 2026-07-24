"""
CLI entry point for deployment validation.

Usage:
    python main.py --version 2.4.1                # validate all deployments in config.yaml
    python main.py --deployment MyApp --version 2.4.1   # validate one deployment
    python main.py --config custom_config.yaml --version 2.4.1
    python main.py --version 2.4.1 --expected-date 2026-07-24   # also check folder mod date
    python main.py --version 2.4.1 --html report.html           # also write an HTML report
    python main.py --version 2.4.1 --previous-version 2.3.0
                                                    # both are available as "{version}" /
                                                    # "{previous_version}" placeholders in
                                                    # apps_folder/log_path/required_paths
    python main.py --version 2.4.1 --tail-lines 50 # show the last 50 lines of the log in the report
    python main.py --deployment MyApp --version 2.4.1 --servers prod1,prod2,dr
                                                    # validate MyApp against every listed
                                                    # server alias (needs a `servers:` map
                                                    # in config.yaml and "{server}"
                                                    # placeholders in its paths)
    python main.py --list                          # show configured deployment names

Exit code is 0 if all checked deployments passed, 1 otherwise.
"""

import argparse
import sys

import yaml

from validator import (
    validate_deployment,
    validate_deployment_for_servers,
    format_report,
    format_html_report,
)


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a deployment: checks logs and Apps folder.")
    parser.add_argument("--config", default="config.yaml", help="Path to config file (default: config.yaml)")
    parser.add_argument("--deployment", help="Name of a single deployment to check (default: all in config)")
    parser.add_argument("--version", help="Version number to look for under the Apps folder")
    parser.add_argument(
        "--previous-version",
        help="Previous version number, available as the \"{previous_version}\" placeholder in "
             "apps_folder/log_path/required_paths (e.g. to confirm a prior-version backup exists). "
             "Overrides previous_version in config.yaml if given.",
    )
    parser.add_argument(
        "--expected-date",
        help="Expected modification date (YYYY-MM-DD, time ignored) of the version folder. "
             "Overrides expected_mod_date in config.yaml if given.",
    )
    parser.add_argument(
        "--tail-lines",
        type=int,
        help="Number of trailing log lines to include in the report (default 20, or "
             "log_tail_lines in config.yaml if set). Pass 0 to omit them. Shown collapsed "
             "in the HTML report.",
    )
    parser.add_argument("--html", help="Path to write an HTML report to, for sharing with stakeholders")
    parser.add_argument(
        "--servers",
        help="Comma-separated list of server aliases to validate against (e.g. prod1,prod2,dr). "
             "Aliases are resolved via the 'servers' map in config.yaml and substituted into any "
             "\"{server}\" placeholder in apps_folder/log_path/required_paths. One result is "
             "produced per alias.",
    )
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

    if args.servers:
        aliases = [a.strip() for a in args.servers.split(",") if a.strip()]
        servers_map = config.get("servers", {})
        results = []
        for d in deployments:
            results.extend(
                validate_deployment_for_servers(
                    d,
                    servers_map,
                    aliases,
                    version=args.version,
                    expected_date=args.expected_date,
                    previous_version=args.previous_version,
                    tail_lines=args.tail_lines,
                )
            )
    else:
        results = [
            validate_deployment(
                d,
                version=args.version,
                expected_date=args.expected_date,
                previous_version=args.previous_version,
                tail_lines=args.tail_lines,
            )
            for d in deployments
        ]

    print(format_report(results))

    if args.html:
        with open(args.html, "w", encoding="utf-8") as f:
            f.write(format_html_report(results))
        print(f"\nHTML report written to {args.html}")

    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
