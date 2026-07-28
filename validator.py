"""
Core validation logic for deployment checks.

Two checks are performed per deployment:
  1. Log check   - does the deployment's log file contain any of the
                   "success" patterns, with none of the "error" patterns
                   showing up after it? Both success and error patterns can
                   be a single regex string or a list of them.
  2. Folder check - does a folder named after the expected version number
                   exist under the deployment's Apps folder?
                   e.g. \\\\serverName\\Apps\\MyApp\\2.4.1
                   Its modification date (day only, not time) can optionally
                   be validated against an expected date. The contents of
                   the parent Apps folder are also captured as extra info.
  Additionally, any number of extra files/folders can be checked for
  existence via `required_paths` (files, folders, or "any").
"""

from __future__ import annotations

import glob
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional, Union


def _as_pattern_list(patterns: Union[str, list[str], None]) -> list[str]:
    """Normalizes a single regex string or a list of them into a list."""
    if not patterns:
        return []
    if isinstance(patterns, str):
        return [patterns]
    return list(patterns)


def _parse_date(value: Union[str, date, None]) -> Optional[date]:
    """Parses a "YYYY-MM-DD" string into a date. Accepts a date object as-is."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value), "%Y-%m-%d").date()


@dataclass
class LogCheckResult:
    checked_path: Optional[str] = None
    success_found: bool = False
    success_line: Optional[str] = None
    matched_success_pattern: Optional[str] = None
    errors_after_success: list[str] = field(default_factory=list)
    suppressed_errors: list[str] = field(default_factory=list)  # errors ignored per ignorable_errors config
    tail_lines: list[str] = field(default_factory=list)  # last N lines of the log, for report context
    error: Optional[str] = None  # set if the check itself couldn't run (e.g. path unreachable)

    @property
    def passed(self) -> bool:
        return self.error is None and self.success_found and not self.errors_after_success


@dataclass
class FolderCheckResult:
    checked_path: Optional[str] = None
    version_folder_found: bool = False
    modified_date: Optional[date] = None
    modified_date_source: Optional[str] = None  # "filesystem" or "override", set alongside modified_date
    expected_date: Optional[date] = None
    date_matches: Optional[bool] = None  # None means no expected date was given, so not checked
    parent_folder: Optional[str] = None
    parent_contents: list[str] = field(default_factory=list)
    current_folder_contents: list[str] = field(default_factory=list)
    date_check_error: Optional[str] = None  # set if modified_date couldn't be read (e.g. transient network hiccup)
    error: Optional[str] = None

    @property
    def passed(self) -> bool:
        if self.error is not None or not self.version_folder_found:
            return False
        if self.expected_date is not None and not self.date_matches:
            return False
        return True


@dataclass
class RequiredPathCheckResult:
    name: Optional[str] = None  # friendly label, e.g. "config" - falls back to checked_path if unset
    checked_path: Optional[str] = None
    expected_type: str = "any"  # "file", "folder", or "any"
    exists: bool = False
    actual_type: Optional[str] = None  # "file" or "folder", set when exists is True
    error: Optional[str] = None

    @property
    def passed(self) -> bool:
        if self.error is not None or not self.exists:
            return False
        if self.expected_type != "any" and self.actual_type != self.expected_type:
            return False
        return True


@dataclass
class DeploymentResult:
    name: str
    version: Optional[str]
    previous_version: Optional[str] = None
    log_result: Optional[LogCheckResult] = None
    folder_result: Optional[FolderCheckResult] = None
    required_path_results: list[RequiredPathCheckResult] = field(default_factory=list)
    alias: Optional[str] = None  # server alias this result is for, when run via --servers
    server_name: Optional[str] = None  # real server hostname the alias resolved to
    config_error: Optional[str] = None  # set if the alias couldn't be resolved at all

    @property
    def passed(self) -> bool:
        if self.config_error is not None:
            return False
        checks = [c for c in (self.log_result, self.folder_result) if c is not None]
        checks.extend(self.required_path_results)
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


def _normalize_ignorable_errors(entries: Union[list, None]) -> list[tuple[re.Pattern, list[re.Pattern]]]:
    """
    Normalizes `ignorable_errors` config entries into (error_pattern,
    recovered_by_patterns) pairs. Each entry is a dict:
        {"error": <regex>, "recovered_by": <regex or list of regex>}
    """
    specs = []
    for entry in entries or []:
        if not isinstance(entry, dict) or "error" not in entry or "recovered_by" not in entry:
            raise ValueError(f"Invalid ignorable_errors entry (need 'error' and 'recovered_by'): {entry!r}")
        error_re = re.compile(entry["error"], re.IGNORECASE)
        recovered_res = [re.compile(p, re.IGNORECASE) for p in _as_pattern_list(entry["recovered_by"])]
        specs.append((error_re, recovered_res))
    return specs


def _is_error_resolved(
    error_line: str,
    later_lines: list[str],
    ignorable_specs: list[tuple[re.Pattern, list[re.Pattern]]],
) -> bool:
    """
    True if `error_line` matches one of the ignorable_errors' `error`
    patterns AND at least one of that same rule's `recovered_by` patterns
    matches a line that comes after it in the log.
    """
    for error_re, recovered_res in ignorable_specs:
        if error_re.search(error_line) and any(rr.search(l) for l in later_lines for rr in recovered_res):
            return True
    return False


def check_log(
    log_path: str,
    success_pattern: Union[str, list[str]],
    error_patterns: Union[str, list[str]],
    tail_lines: int = 20,
    ignorable_errors: Union[list, None] = None,
) -> LogCheckResult:
    """
    Reads the log file and looks for any of `success_pattern` (regex,
    case-insensitive - pass a list to match multiple possible "success"
    phrasings). Any of `error_patterns` (regex, case-insensitive - also a
    list, for multiple possible "failure" phrasings) found on lines AFTER
    the success line count as failures (e.g. crash right after startup).

    `ignorable_errors`, if given, lets a matched error be excused if it's
    later followed by a "recovered" line - e.g. a transient
    "trying to connect" error that's fine as long as "connected" shows up
    afterward. Each entry is {"error": <regex>, "recovered_by": <regex or
    list of regex>}; a suppressed error still shows up in
    `suppressed_errors` for visibility, just not in `errors_after_success`.

    `tail_lines`, if > 0, captures the last N lines of the log (regardless
    of pass/fail) for extra context in the report. Pass 0 to skip this.
    """
    result = LogCheckResult()
    try:
        resolved_path = _resolve_log_file(log_path)
        result.checked_path = resolved_path

        with open(resolved_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        if tail_lines > 0:
            result.tail_lines = [line.strip() for line in lines[-tail_lines:]]

        success_patterns = _as_pattern_list(success_pattern)
        success_res = [(p, re.compile(p, re.IGNORECASE)) for p in success_patterns]
        error_res = [re.compile(p, re.IGNORECASE) for p in _as_pattern_list(error_patterns)]
        ignorable_specs = _normalize_ignorable_errors(ignorable_errors)

        success_idx = None
        for i, line in enumerate(lines):
            for pattern_str, sr in success_res:
                if sr.search(line):
                    success_idx = i
                    result.success_found = True
                    result.success_line = line.strip()
                    result.matched_success_pattern = pattern_str
                    break
            if success_idx is not None:
                break

        if success_idx is not None:
            rest = lines[success_idx + 1:]
            for i, line in enumerate(rest):
                if any(er.search(line) for er in error_res):
                    if ignorable_specs and _is_error_resolved(line, rest[i + 1:], ignorable_specs):
                        result.suppressed_errors.append(line.strip())
                    else:
                        result.errors_after_success.append(line.strip())

    except FileNotFoundError as e:
        result.error = f"Log path not found or unreachable: {e}"
    except PermissionError as e:
        result.error = f"Permission denied reading log: {e}"
    except OSError as e:
        # Covers UNC path issues, e.g. server offline / VPN not connected
        result.error = f"Could not access log path (server unreachable?): {e}"

    return result


def _getmtime_with_retry(path: str, attempts: int = 3, delay: float = 0.5) -> float:
    """
    Reading mtime on a UNC/network path can fail intermittently (SMB
    hiccups, DFS referral delays, AV briefly locking the folder) even though
    the path is genuinely there. Retry a few times with a short delay before
    giving up. Uses os.stat().st_mtime directly (os.path.getmtime is just a
    thin wrapper around the same stat() call/syscall, so this is equivalent -
    but a single stat() call is preferable if callers need st_mtime plus
    other attributes off the same result).
    """
    last_error = None
    for attempt in range(attempts):
        try:
            return os.stat(path).st_mtime
        except OSError as e:
            last_error = e
            if attempt < attempts - 1:
                time.sleep(delay)
    raise last_error


def check_apps_folder(
    apps_folder: str,
    version: str,
    expected_date: Union[str, date, None] = None,
    modified_date_override: Union[str, date, None] = None,
) -> FolderCheckResult:
    """
    Checks whether a subfolder named exactly `version` exists directly under
    `apps_folder`, e.g. apps_folder=\\\\server\\Apps\\MyApp, version=2.4.1
    -> looks for \\\\server\\Apps\\MyApp\\2.4.1

    If `expected_date` is given ("YYYY-MM-DD" or a date), the version
    folder's modification date (day only, time is ignored) is compared
    against it. The contents of `apps_folder` itself (the parent folder
    where the check runs) and of the version folder itself (the current
    folder) are captured as extra info for the report.

    If `modified_date_override` is given, it's used directly as the folder's
    modification date instead of reading it from the filesystem - useful
    when the actual date is already known from elsewhere (e.g. a deployment
    tool) and you'd rather not depend on a stat() call over the network at
    all. Otherwise, the version folder's mtime is read off the same
    os.scandir() call used to list `apps_folder` where possible - on
    Windows/SMB shares in particular, a DirEntry's stat() is typically
    satisfied from data already fetched during that directory enumeration,
    avoiding a second network round-trip to the target folder specifically.
    Only if that's unavailable (scandir itself failed, or the cached stat()
    failed) does it fall back to a direct, retried stat() call. A failure to
    read the modification date either way does NOT fail the whole folder
    check by itself - it's recorded in `date_check_error`. It only affects
    `passed` if `expected_date` was actually requested, since then the date
    requirement can't be confirmed either way.
    """
    result = FolderCheckResult()
    target = os.path.join(apps_folder, version)
    result.checked_path = target
    result.parent_folder = apps_folder
    result.expected_date = _parse_date(expected_date)

    try:
        if not os.path.isdir(apps_folder):
            result.error = f"Apps folder not found or unreachable: {apps_folder}"
            return result

        version_entry = None
        scandir_ok = False
        try:
            with os.scandir(apps_folder) as it:
                entries = list(it)
            scandir_ok = True
            result.parent_contents = sorted(e.name for e in entries)
            version_entry = next((e for e in entries if e.name == version), None)
        except OSError:
            pass  # listing is supplementary info only; don't fail the check over it

        if scandir_ok:
            # We already have a definitive listing - trust it instead of a
            # separate os.path.isdir(target) network round-trip.
            result.version_folder_found = version_entry is not None and version_entry.is_dir()
        else:
            result.version_folder_found = os.path.isdir(target)

        if result.version_folder_found:
            if modified_date_override is not None:
                result.modified_date = _parse_date(modified_date_override)
                result.modified_date_source = "override"
                if result.expected_date is not None:
                    result.date_matches = result.modified_date == result.expected_date
            else:
                mtime = None
                if version_entry is not None:
                    try:
                        mtime = version_entry.stat().st_mtime
                    except OSError:
                        mtime = None
                if mtime is None:
                    try:
                        mtime = _getmtime_with_retry(target)
                    except OSError as e:
                        result.date_check_error = f"Could not read modification date after retries (transient network issue?): {e}"

                if mtime is not None:
                    result.modified_date = datetime.fromtimestamp(mtime).date()
                    result.modified_date_source = "filesystem"
                    if result.expected_date is not None:
                        result.date_matches = result.modified_date == result.expected_date

            try:
                result.current_folder_contents = sorted(os.listdir(target))
            except OSError:
                pass  # listing is supplementary info only; don't fail the check over it

    except PermissionError as e:
        result.error = f"Permission denied accessing apps folder: {e}"
    except OSError as e:
        result.error = f"Could not access apps folder (server unreachable?): {e}"

    return result


def _normalize_path_specs(paths: Union[list, None]) -> list[tuple[Optional[str], str, str]]:
    """
    Normalizes `required_paths` (or legacy `required_folders`) config entries
    into (label, path, expected_type) triples. Each entry can be a plain path
    string (expected_type defaults to "any" - exists as either a file or a
    folder), or a dict {"name": ..., "path": ..., "type": "file"|"folder"|"any"}
    to give it a friendly label and/or enforce what kind of path it must be.
    """
    specs = []
    for entry in paths or []:
        if isinstance(entry, str):
            specs.append((None, entry, "any"))
        elif isinstance(entry, dict):
            expected_type = entry.get("type", "any")
            if expected_type not in ("file", "folder", "any"):
                raise ValueError(f"Invalid type {expected_type!r} in required_paths entry: {entry!r}")
            specs.append((entry.get("name"), entry["path"], expected_type))
        else:
            raise ValueError(f"Invalid required_paths entry: {entry!r}")
    return specs


def check_required_paths(apps_folder: str, paths: Union[list, None]) -> list[RequiredPathCheckResult]:
    """
    Checks that each path in `paths` exists - as a file, a folder, or either
    ("any", the default). A relative path is resolved under `apps_folder`; an
    absolute/UNC path is used as-is - so you can check e.g. a "config"
    subfolder or a "version.txt" file next to the version folder, or an
    entirely separate path elsewhere on the server.
    """
    results = []
    for label, path, expected_type in _normalize_path_specs(paths):
        result = RequiredPathCheckResult(name=label, expected_type=expected_type)
        target = path if os.path.isabs(path) else os.path.join(apps_folder, path)
        result.checked_path = target
        try:
            if os.path.isdir(target):
                result.exists = True
                result.actual_type = "folder"
            elif os.path.isfile(target):
                result.exists = True
                result.actual_type = "file"
        except OSError as e:
            result.error = f"Could not check path: {e}"
        results.append(result)
    return results


def _substitute_placeholders(value, substitutions: dict[str, str]):
    """
    Replaces any "{name}" placeholder in `value` (a string, a list of
    strings, or a required_paths-style dict/list) with substitutions[name],
    for each name present in `substitutions`. Non-string, non-list, non-dict
    values are returned unchanged. Uses plain substring replacement (not
    str.format), so it's safe even when the value also contains unrelated
    braces, e.g. a regex quantifier like "{2,4}" in an error pattern.
    """
    if isinstance(value, str):
        for name, replacement in substitutions.items():
            if replacement is not None:
                value = value.replace("{" + name + "}", replacement)
        return value
    if isinstance(value, list):
        return [_substitute_placeholders(v, substitutions) for v in value]
    if isinstance(value, dict):
        new_entry = dict(value)
        if "path" in new_entry:
            new_entry["path"] = _substitute_placeholders(new_entry["path"], substitutions)
        return new_entry
    return value


def _substitute_config(deployment_cfg: dict, substitutions: dict[str, str]) -> dict:
    """
    Returns a copy of `deployment_cfg` with placeholders (e.g. "{version}",
    "{previous_version}") substituted into apps_folder, log_path,
    success_pattern, error_patterns, and required_paths/required_folders.
    Keys not present in `deployment_cfg` are left absent in the result.
    """
    substitutions = {k: v for k, v in substitutions.items() if v is not None}
    if not substitutions:
        return deployment_cfg

    resolved = dict(deployment_cfg)
    for key in ("apps_folder", "log_path", "success_pattern", "error_patterns", "required_paths", "required_folders"):
        if key in deployment_cfg:
            resolved[key] = _substitute_placeholders(deployment_cfg[key], substitutions)
    return resolved


def validate_deployment(
    deployment_cfg: dict,
    version: Optional[str] = None,
    expected_date: Union[str, date, None] = None,
    previous_version: Optional[str] = None,
    tail_lines: Optional[int] = None,
    modified_date: Union[str, date, None] = None,
) -> DeploymentResult:
    """
    Runs whichever checks are configured/applicable for a single deployment entry.
    `version` overrides deployment_cfg.get("version") if provided.
    `expected_date` (day only, "YYYY-MM-DD") overrides deployment_cfg.get("expected_mod_date")
    if provided, and is validated against the version folder's modification date.
    `previous_version` overrides deployment_cfg.get("previous_version") if provided.
    `tail_lines` overrides deployment_cfg.get("log_tail_lines") if provided (default 20 if
    neither given); the last N lines of the log are captured for report context.
    `modified_date` overrides deployment_cfg.get("modified_date") if provided - when set, it's
    used directly as the version folder's modification date instead of reading it from the
    filesystem (e.g. if you already know it from elsewhere and don't want to depend on a
    network stat() call).
    `deployment_cfg.get("ignorable_errors")` lets an error be excused if a later log line
    resolves it (e.g. "trying to connect" followed by "connected") - see check_log.

    Both `version` and `previous_version` are also substituted as "{version}"
    / "{previous_version}" placeholders into apps_folder, log_path,
    success_pattern, error_patterns, and required_paths/required_folders -
    e.g. a required path like "\\\\server\\Backups\\MyApp\\{previous_version}"
    to confirm a backup of the prior version exists.
    """
    name = deployment_cfg["name"]
    version = version or deployment_cfg.get("version")
    previous_version = previous_version or deployment_cfg.get("previous_version")
    modified_date = modified_date or deployment_cfg.get("modified_date")
    if tail_lines is None:
        tail_lines = deployment_cfg.get("log_tail_lines", 20)

    cfg = _substitute_config(deployment_cfg, {"version": version, "previous_version": previous_version})

    result = DeploymentResult(name=name, version=version, previous_version=previous_version)

    log_path = cfg.get("log_path")
    if log_path:
        result.log_result = check_log(
            log_path=log_path,
            success_pattern=cfg.get("success_pattern", "success"),
            error_patterns=cfg.get("error_patterns", ["ERROR", "Exception", "FAILED"]),
            tail_lines=tail_lines,
            ignorable_errors=cfg.get("ignorable_errors"),
        )

    apps_folder = cfg.get("apps_folder")
    if apps_folder and version:
        result.folder_result = check_apps_folder(
            apps_folder,
            version,
            expected_date=expected_date or cfg.get("expected_mod_date"),
            modified_date_override=modified_date,
        )

    required_paths = cfg.get("required_paths", []) + cfg.get("required_folders", [])
    if apps_folder and required_paths:
        result.required_path_results = check_required_paths(apps_folder, required_paths)

    return result


def _substitute_server(value: Optional[str], server_name: str) -> Optional[str]:
    if value is None:
        return None
    return value.replace("{server}", server_name)


def resolve_deployment_for_server(deployment_cfg: dict, server_name: str) -> dict:
    """
    Returns a copy of `deployment_cfg` with any "{server}" placeholder in
    apps_folder, log_path, and required_paths/required_folders path values
    substituted with `server_name`. Deployments that don't use the
    placeholder are returned unchanged (aside from the copy).
    """
    resolved = dict(deployment_cfg)
    resolved["apps_folder"] = _substitute_server(deployment_cfg.get("apps_folder"), server_name)
    resolved["log_path"] = _substitute_server(deployment_cfg.get("log_path"), server_name)

    def _sub_path_entry(entry):
        if isinstance(entry, str):
            return _substitute_server(entry, server_name)
        if isinstance(entry, dict):
            new_entry = dict(entry)
            if "path" in new_entry:
                new_entry["path"] = _substitute_server(new_entry["path"], server_name)
            return new_entry
        return entry

    for key in ("required_paths", "required_folders"):
        if deployment_cfg.get(key):
            resolved[key] = [_sub_path_entry(e) for e in deployment_cfg[key]]

    return resolved


def validate_deployment_for_servers(
    deployment_cfg: dict,
    servers: dict,
    aliases: list[str],
    version: Optional[str] = None,
    expected_date: Union[str, date, None] = None,
    previous_version: Optional[str] = None,
    tail_lines: Optional[int] = None,
    modified_date: Union[str, date, None] = None,
) -> list[DeploymentResult]:
    """
    Runs validate_deployment once per server alias in `aliases`, resolving
    each alias to a real hostname via `servers` (alias -> hostname) and
    substituting it into any "{server}" placeholder in the deployment's
    paths ("{version}"/"{previous_version}" are substituted too, inside
    validate_deployment). Returns one DeploymentResult per alias, tagged
    with .alias and .server_name. An alias missing from `servers` produces
    a failed result with .config_error set, rather than raising and
    aborting the whole run.
    """
    results = []
    for alias in aliases:
        server_name = servers.get(alias)
        if server_name is None:
            result = DeploymentResult(
                name=deployment_cfg["name"],
                version=version or deployment_cfg.get("version"),
                previous_version=previous_version or deployment_cfg.get("previous_version"),
            )
            result.alias = alias
            result.config_error = f"Unknown server alias '{alias}' - not found in the 'servers' config map"
            results.append(result)
            continue

        resolved_cfg = resolve_deployment_for_server(deployment_cfg, server_name)
        result = validate_deployment(
            resolved_cfg,
            version=version,
            expected_date=expected_date,
            previous_version=previous_version,
            tail_lines=tail_lines,
            modified_date=modified_date,
        )
        result.alias = alias
        result.server_name = server_name
        results.append(result)

    return results


def format_report(results: list[DeploymentResult]) -> str:
    lines = []
    lines.append(f"Deployment Validation Report - {datetime.now():%Y-%m-%d %H:%M:%S}")
    lines.append("=" * 60)

    for r in results:
        status = "PASS" if r.passed else "FAIL"
        server_tag = f" [{r.alias} -> {r.server_name}]" if r.server_name else (f" [{r.alias}]" if r.alias else "")
        version_tag = ""
        if r.version:
            version_tag = f" (version {r.version}" + (f", previous {r.previous_version}" if r.previous_version else "") + ")"
        lines.append(f"\n[{status}] {r.name}{server_tag}{version_tag}")

        if r.config_error:
            lines.append(f"   Config error: {r.config_error}")
            continue

        if r.log_result:
            lr = r.log_result
            if lr.error:
                lines.append(f"   Log check   : ERROR - {lr.error}")
            else:
                mark = "OK" if lr.success_found else "MISSING"
                lines.append(f"   Log check   : {mark} - checked {lr.checked_path}")
                if lr.success_found:
                    lines.append(f"       matched pattern \"{lr.matched_success_pattern}\": \"{lr.success_line}\"")
                if lr.errors_after_success:
                    lines.append(f"       {len(lr.errors_after_success)} error line(s) found after success:")
                    for e in lr.errors_after_success[:5]:
                        lines.append(f"         - {e}")
                if lr.suppressed_errors:
                    lines.append(f"       {len(lr.suppressed_errors)} error line(s) ignored (later resolved):")
                    for e in lr.suppressed_errors[:5]:
                        lines.append(f"         - {e}")
                if lr.tail_lines:
                    lines.append(f"       last {len(lr.tail_lines)} line(s) of log:")
                    for line in lr.tail_lines:
                        lines.append(f"         | {line}")

        if r.folder_result:
            fr = r.folder_result
            if fr.error:
                lines.append(f"   Folder check: ERROR - {fr.error}")
            else:
                mark = "OK" if fr.version_folder_found else "MISSING"
                lines.append(f"   Folder check: {mark} - {fr.checked_path}")
                if fr.modified_date:
                    source_tag = " (provided)" if fr.modified_date_source == "override" else ""
                    lines.append(f"       modified on: {fr.modified_date}{source_tag}")
                    if fr.expected_date is not None:
                        date_mark = "MATCH" if fr.date_matches else "MISMATCH"
                        lines.append(f"       expected on: {fr.expected_date} [{date_mark}]")
                elif fr.date_check_error:
                    lines.append(f"       modified on: UNKNOWN - {fr.date_check_error}")
                    if fr.expected_date is not None:
                        lines.append(f"       expected on: {fr.expected_date} [UNVERIFIED]")
                if fr.current_folder_contents:
                    lines.append(f"       current folder ({fr.checked_path}) contains {len(fr.current_folder_contents)} item(s):")
                    for item in fr.current_folder_contents:
                        lines.append(f"         - {item}")
                if fr.parent_contents:
                    lines.append(f"       parent folder ({fr.parent_folder}) contains {len(fr.parent_contents)} item(s):")
                    for item in fr.parent_contents:
                        lines.append(f"         - {item}")

        for pr in r.required_path_results:
            label = pr.name or pr.checked_path
            if pr.error:
                lines.append(f"   Path check [{label}]: ERROR - {pr.error}")
            elif not pr.exists:
                lines.append(f"   Path check [{label}]: MISSING - {pr.checked_path}")
            elif pr.expected_type != "any" and pr.actual_type != pr.expected_type:
                lines.append(
                    f"   Path check [{label}]: WRONG TYPE - expected {pr.expected_type}, "
                    f"found {pr.actual_type} at {pr.checked_path}"
                )
            else:
                lines.append(f"   Path check [{label}]: OK ({pr.actual_type}) - {pr.checked_path}")

    lines.append("\n" + "=" * 60)
    passed = sum(1 for r in results if r.passed)
    lines.append(f"Summary: {passed}/{len(results)} deployment(s) passed")

    return "\n".join(lines)


def format_html_report(results: list[DeploymentResult]) -> str:
    """
    Renders the same information as `format_report` as a self-contained HTML
    page (inline CSS, no external assets) suitable for emailing or sharing
    with stakeholders.
    """
    import html as _html

    def esc(value: object) -> str:
        return _html.escape(str(value)) if value is not None else ""

    passed_count = sum(1 for r in results if r.passed)
    total = len(results)
    overall_ok = passed_count == total and total > 0

    rows = []
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        status_class = "pass" if r.passed else "fail"
        if r.version:
            prev_html = f", previous {esc(r.previous_version)}" if r.previous_version else ""
            version_html = f" <span class='version'>(version {esc(r.version)}{prev_html})</span>"
        else:
            version_html = ""
        if r.server_name:
            server_html = f" <span class='version'>[{esc(r.alias)} -&gt; {esc(r.server_name)}]</span>"
        elif r.alias:
            server_html = f" <span class='version'>[{esc(r.alias)}]</span>"
        else:
            server_html = ""

        sections = []

        if r.config_error:
            sections.append(f"<div class='check err'><strong>Config error:</strong> {esc(r.config_error)}</div>")

        if not r.config_error and r.log_result:
            lr = r.log_result
            if lr.error:
                sections.append(f"<div class='check err'><strong>Log check: ERROR</strong> - {esc(lr.error)}</div>")
            else:
                mark = "OK" if lr.success_found else "MISSING"
                mark_class = "ok" if lr.success_found else "missing"
                body = [f"<div class='check'><strong>Log check: <span class='{mark_class}'>{mark}</span></strong> - checked <code>{esc(lr.checked_path)}</code>"]
                if lr.success_found:
                    body.append(f"<div class='detail'>matched pattern <code>{esc(lr.matched_success_pattern)}</code>: \"{esc(lr.success_line)}\"</div>")
                if lr.errors_after_success:
                    body.append(f"<div class='detail err-text'>{len(lr.errors_after_success)} error line(s) found after success:<ul>")
                    for e in lr.errors_after_success[:5]:
                        body.append(f"<li>{esc(e)}</li>")
                    body.append("</ul></div>")
                if lr.suppressed_errors:
                    body.append(
                        f"<details class='collapsible'><summary>{len(lr.suppressed_errors)} error line(s) ignored (later resolved)</summary><ul>"
                    )
                    for e in lr.suppressed_errors[:5]:
                        body.append(f"<li>{esc(e)}</li>")
                    body.append("</ul></details>")
                if lr.tail_lines:
                    tail_text = "\n".join(esc(line) for line in lr.tail_lines)
                    body.append(
                        f"<details class='collapsible'><summary>Last {len(lr.tail_lines)} line(s) of log</summary>"
                        f"<pre class='log-tail'>{tail_text}</pre></details>"
                    )
                body.append("</div>")
                sections.append("".join(body))

        if r.folder_result:
            fr = r.folder_result
            if fr.error:
                sections.append(f"<div class='check err'><strong>Folder check: ERROR</strong> - {esc(fr.error)}</div>")
            else:
                mark = "OK" if fr.version_folder_found else "MISSING"
                mark_class = "ok" if fr.version_folder_found else "missing"
                body = [f"<div class='check'><strong>Folder check: <span class='{mark_class}'>{mark}</span></strong> - <code>{esc(fr.checked_path)}</code>"]
                if fr.modified_date:
                    source_tag = " <em>(provided)</em>" if fr.modified_date_source == "override" else ""
                    body.append(f"<div class='detail'>modified on: {esc(fr.modified_date)}{source_tag}</div>")
                    if fr.expected_date is not None:
                        date_class = "ok" if fr.date_matches else "missing"
                        date_mark = "MATCH" if fr.date_matches else "MISMATCH"
                        body.append(f"<div class='detail'>expected on: {esc(fr.expected_date)} - <span class='{date_class}'>{date_mark}</span></div>")
                elif fr.date_check_error:
                    body.append(f"<div class='detail err-text'>modified on: UNKNOWN - {esc(fr.date_check_error)}</div>")
                    if fr.expected_date is not None:
                        body.append(f"<div class='detail'>expected on: {esc(fr.expected_date)} - <span class='missing'>UNVERIFIED</span></div>")
                if fr.current_folder_contents:
                    body.append(
                        f"<details class='collapsible'><summary>Current folder contents "
                        f"({esc(fr.checked_path)}, {len(fr.current_folder_contents)} item(s))</summary>"
                        f"<ul class='parent-list'>"
                    )
                    for item in fr.current_folder_contents:
                        body.append(f"<li>{esc(item)}</li>")
                    body.append("</ul></details>")
                if fr.parent_contents:
                    body.append(
                        f"<details class='collapsible'><summary>Parent folder contents "
                        f"({esc(fr.parent_folder)}, {len(fr.parent_contents)} item(s))</summary>"
                        f"<ul class='parent-list'>"
                    )
                    for item in fr.parent_contents:
                        body.append(f"<li>{esc(item)}</li>")
                    body.append("</ul></details>")
                body.append("</div>")
                sections.append("".join(body))

        for pr in r.required_path_results:
            label = esc(pr.name or pr.checked_path)
            if pr.error:
                sections.append(f"<div class='check err'><strong>Path check [{label}]: ERROR</strong> - {esc(pr.error)}</div>")
            elif not pr.exists:
                sections.append(
                    f"<div class='check'><strong>Path check [{label}]: <span class='missing'>MISSING</span></strong> - <code>{esc(pr.checked_path)}</code></div>"
                )
            elif pr.expected_type != "any" and pr.actual_type != pr.expected_type:
                sections.append(
                    f"<div class='check'><strong>Path check [{label}]: <span class='missing'>WRONG TYPE</span></strong>"
                    f" - expected {esc(pr.expected_type)}, found {esc(pr.actual_type)} at <code>{esc(pr.checked_path)}</code></div>"
                )
            else:
                sections.append(
                    f"<div class='check'><strong>Path check [{label}]: <span class='ok'>OK ({esc(pr.actual_type)})</span></strong> - <code>{esc(pr.checked_path)}</code></div>"
                )

        rows.append(f"""
        <section class="card {status_class}">
          <h2><span class="badge {status_class}">{status}</span> {esc(r.name)}{server_html}{version_html}</h2>
          {''.join(sections)}
        </section>""")

    generated_at = f"{datetime.now():%Y-%m-%d %H:%M:%S}"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Deployment Validation Report - {esc(generated_at)}</title>
<style>
  body {{ font-family: -apple-system, Segoe UI, Roboto, Arial, sans-serif; background: #f4f5f7; color: #1f2328; margin: 0; padding: 2rem; }}
  h1 {{ font-size: 1.4rem; margin-bottom: 0.25rem; }}
  .meta {{ color: #57606a; margin-bottom: 1.5rem; }}
  .summary {{ display: inline-block; padding: 0.5rem 1rem; border-radius: 6px; font-weight: 600; margin-bottom: 1.5rem; }}
  .summary.pass {{ background: #dafbe1; color: #116329; }}
  .summary.fail {{ background: #ffebe9; color: #82071e; }}
  .card {{ background: #fff; border: 1px solid #d0d7de; border-left: 5px solid #d0d7de; border-radius: 8px; padding: 1rem 1.25rem; margin-bottom: 1rem; }}
  .card.pass {{ border-left-color: #1a7f37; }}
  .card.fail {{ border-left-color: #cf222e; }}
  .card h2 {{ font-size: 1.05rem; margin: 0 0 0.75rem 0; }}
  .badge {{ display: inline-block; font-size: 0.75rem; font-weight: 700; padding: 0.15rem 0.5rem; border-radius: 4px; margin-right: 0.5rem; vertical-align: middle; }}
  .badge.pass {{ background: #1a7f37; color: #fff; }}
  .badge.fail {{ background: #cf222e; color: #fff; }}
  .version {{ color: #57606a; font-weight: 400; font-size: 0.9rem; }}
  .check {{ margin: 0.5rem 0; padding-bottom: 0.5rem; border-bottom: 1px solid #eaeef2; }}
  .check:last-child {{ border-bottom: none; }}
  .check.err {{ color: #82071e; }}
  .detail {{ margin: 0.25rem 0 0 1rem; font-size: 0.9rem; color: #424a53; }}
  .err-text {{ color: #82071e; }}
  .ok {{ color: #1a7f37; font-weight: 700; }}
  .missing {{ color: #cf222e; font-weight: 700; }}
  code {{ background: #f6f8fa; padding: 0.1rem 0.35rem; border-radius: 4px; font-size: 0.85rem; }}
  ul {{ margin: 0.25rem 0; padding-left: 1.25rem; }}
  ul.parent-list {{ max-height: 10rem; overflow-y: auto; }}
  details.collapsible {{ margin: 0.4rem 0 0 1rem; font-size: 0.9rem; }}
  details.collapsible summary {{ cursor: pointer; color: #424a53; font-weight: 600; }}
  details.collapsible summary:hover {{ color: #1f2328; }}
  details.collapsible[open] summary {{ margin-bottom: 0.35rem; }}
  pre.log-tail {{ background: #0d1117; color: #e6edf3; padding: 0.75rem; border-radius: 6px; max-height: 16rem; overflow-y: auto; font-size: 0.8rem; white-space: pre-wrap; word-break: break-word; }}
</style>
</head>
<body>
  <h1>Deployment Validation Report</h1>
  <div class="meta">Generated {esc(generated_at)}</div>
  <div class="summary {'pass' if overall_ok else 'fail'}">{passed_count}/{total} deployment(s) passed</div>
  {''.join(rows)}
</body>
</html>
"""
