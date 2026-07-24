"""
Core validation logic for deployment checks.

Two checks are performed per deployment:
  1. Log check   - does the deployment's log file contain a "success" line,
                   with no error patterns showing up after it?
  2. Folder check - does a folder named after the expected version number
                   exist under the deployment's Apps folder?
                   e.g. \\\\serverName\\Apps\\MyApp\\2.4.1
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class LogCheckResult:
    checked_path: Optional[str] = None
    success_found: bool = False
    success_line: Optional[str] = None
    errors_after_success: list[str] = field(default_factory=list)
    error: Optional[str] = None  # set if the check itself couldn't run (e.g. path unreachable)

    @property
    def passed(self) -> bool:
        return self.error is None and self.success_found and not self.errors_after_success


@dataclass
class FolderCheckResult:
    checked_path: Optional[str] = None
    version_folder_found: bool = False
    error: Optional[str] = None

    @property
    def passed(self) -> bool:
        return self.error is None and self.version_folder_found


@dataclass
class DeploymentResult:
    name: str
    version: Optional[str]
    log_result: Optional[LogCheckResult] = None
    folder_result: Optional[FolderCheckResult] = None

    @property
    def passed(self) -> bool:
        checks = [c for c in (self.log_result, self.folder_result) if c is not None]
        return bool(checks) and all(c.passed for c in checks)


def _resolve_log_file(log_path: str) -> str:
    """
    log_path can be a specific file or a directory. If it's a directory,
    pick the most recently modified *.log file inside it.
    """
    if os.path.isdir(log_path):
        candidates = glob.glob(os.path.join(log_path, "*.log"))
        if not candidates:
            raise FileNotFoundError(f"No .log files found in directory: {log_path}")
        return max(candidates, key=os.path.getmtime)
    return log_path


def check_log(log_path: str, success_pattern: str, error_patterns: list[str]) -> LogCheckResult:
    """
    Reads the log file and looks for `success_pattern` (regex, case-insensitive).
    Any of `error_patterns` (regex, case-insensitive) found on lines AFTER the
    success line count as failures (e.g. crash right after startup).
    """
    result = LogCheckResult()
    try:
        resolved_path = _resolve_log_file(log_path)
        result.checked_path = resolved_path

        with open(resolved_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        success_re = re.compile(success_pattern, re.IGNORECASE)
        error_res = [re.compile(p, re.IGNORECASE) for p in error_patterns]

        success_idx = None
        for i, line in enumerate(lines):
            if success_re.search(line):
                success_idx = i
                result.success_found = True
                result.success_line = line.strip()
                break

        if success_idx is not None:
            for line in lines[success_idx + 1:]:
                if any(er.search(line) for er in error_res):
                    result.errors_after_success.append(line.strip())

    except FileNotFoundError as e:
        result.error = f"Log path not found or unreachable: {e}"
    except PermissionError as e:
        result.error = f"Permission denied reading log: {e}"
    except OSError as e:
        # Covers UNC path issues, e.g. server offline / VPN not connected
        result.error = f"Could not access log path (server unreachable?): {e}"

    return result


def check_apps_folder(apps_folder: str, version: str) -> FolderCheckResult:
    """
    Checks whether a subfolder named exactly `version` exists directly under
    `apps_folder`, e.g. apps_folder=\\\\server\\Apps\\MyApp, version=2.4.1
    -> looks for \\\\server\\Apps\\MyApp\\2.4.1
    """
    result = FolderCheckResult()
    target = os.path.join(apps_folder, version)
    result.checked_path = target

    try:
        if not os.path.isdir(apps_folder):
            result.error = f"Apps folder not found or unreachable: {apps_folder}"
            return result

        result.version_folder_found = os.path.isdir(target)

    except PermissionError as e:
        result.error = f"Permission denied accessing apps folder: {e}"
    except OSError as e:
        result.error = f"Could not access apps folder (server unreachable?): {e}"

    return result


def validate_deployment(deployment_cfg: dict, version: Optional[str] = None) -> DeploymentResult:
    """
    Runs whichever checks are configured/applicable for a single deployment entry.
    `version` overrides deployment_cfg.get("version") if provided.
    """
    name = deployment_cfg["name"]
    version = version or deployment_cfg.get("version")
    result = DeploymentResult(name=name, version=version)

    log_path = deployment_cfg.get("log_path")
    if log_path:
        result.log_result = check_log(
            log_path=log_path,
            success_pattern=deployment_cfg.get("success_pattern", "success"),
            error_patterns=deployment_cfg.get("error_patterns", ["ERROR", "Exception", "FAILED"]),
        )

    apps_folder = deployment_cfg.get("apps_folder")
    if apps_folder and version:
        result.folder_result = check_apps_folder(apps_folder, version)

    return result


def format_report(results: list[DeploymentResult]) -> str:
    lines = []
    lines.append(f"Deployment Validation Report - {datetime.now():%Y-%m-%d %H:%M:%S}")
    lines.append("=" * 60)

    for r in results:
        status = "PASS" if r.passed else "FAIL"
        lines.append(f"\n[{status}] {r.name}" + (f" (version {r.version})" if r.version else ""))

        if r.log_result:
            lr = r.log_result
            if lr.error:
                lines.append(f"   Log check   : ERROR - {lr.error}")
            else:
                mark = "OK" if lr.success_found else "MISSING"
                lines.append(f"   Log check   : {mark} - checked {lr.checked_path}")
                if lr.success_found:
                    lines.append(f"       matched: \"{lr.success_line}\"")
                if lr.errors_after_success:
                    lines.append(f"       {len(lr.errors_after_success)} error line(s) found after success:")
                    for e in lr.errors_after_success[:5]:
                        lines.append(f"         - {e}")

        if r.folder_result:
            fr = r.folder_result
            if fr.error:
                lines.append(f"   Folder check: ERROR - {fr.error}")
            else:
                mark = "OK" if fr.version_folder_found else "MISSING"
                lines.append(f"   Folder check: {mark} - {fr.checked_path}")

    lines.append("\n" + "=" * 60)
    passed = sum(1 for r in results if r.passed)
    lines.append(f"Summary: {passed}/{len(results)} deployment(s) passed")

    return "\n".join(lines)
