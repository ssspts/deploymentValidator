# Deployment Validator

Checks two things after a deployment, so you don't have to do it by hand:

1. **Logs** - the log file contains a success line (one of possibly several
   configured success patterns), with none of the configured error patterns
   showing up after it. An error can be excused via `ignorable_errors` if a
   later line resolves it (e.g. a transient "trying to connect" that's fine
   as long as "connected" shows up afterward).
2. **Apps folder** - a subfolder named after the version number exists under
   the deployment's Apps folder on `\\serverName`, optionally with its
   modification date (day only) matching an expected date. The contents of
   the version folder itself and of its parent Apps folder are also
   captured as extra info in the report (collapsible in the HTML report).
3. **Other required files/folders** (optional) - any additional paths you
   list under `required_paths` (e.g. a `config` subfolder, a `version.txt`
   marker file, or a completely separate shared path) are checked for
   existence too, optionally enforcing whether each must specifically be a
   file or a folder.

## Setup

```
pip install -r requirements.txt
copy config.example.yaml config.yaml
```

Edit `config.yaml`: set `apps_folder`, `log_path`, `success_pattern`, and
`error_patterns` for each deployment. See comments in `config.example.yaml`
for details.

## Usage

```
python main.py --version 2.4.1
python main.py --deployment MyApp --version 2.4.1
python main.py --version 2.4.1 --expected-date 2026-07-24
python main.py --version 2.4.1 --html report.html
python main.py --deployment MyApp --version 2.4.1 --servers prod1,prod2,dr
python main.py --version 2.4.1 --previous-version 2.3.0
python main.py --version 2.4.1 --tail-lines 50
python main.py --version 2.4.1 --modified-date 2026-07-24
python main.py --params params.yaml
python main.py --list
```

Exit code 0 = all checks passed, 1 = something failed or a path was
unreachable (e.g. not connected to VPN / `\\serverName` not reachable).

## Notes

- `log_path` can point to a specific file, or a folder - if it's a folder,
  the newest `*.log` file inside is used.
- `success_pattern` / `error_patterns` are regex, case-insensitive, and each
  can be a single string or a list of strings - use a list to match multiple
  possible success/failure phrasings.
- `ignorable_errors` excuses a matched error if a later line in the log
  resolves it - each entry is `{error: <regex>, recovered_by: <regex or list
  of regex>}`. E.g. an "ERROR: trying to connect" line followed later by a
  "connected" line won't fail the check; it's still shown in the report as
  an ignored error, just not counted as a failure. Only lines *after* the
  error line are checked for the recovery - the config option is regex-only
  (no CLI/params equivalent, same as `success_pattern`/`error_patterns`).
- The folder check looks for an exact match: `apps_folder/<version>`.
- `--expected-date YYYY-MM-DD` (or `expected_mod_date` in config.yaml)
  validates the version folder's modification date (day only, time is
  ignored) against that date.
- Both the version folder's own contents ("current folder") and its parent
  Apps folder's contents are listed in every report as additional context,
  regardless of pass/fail - collapsed by default in the HTML report.
- `required_paths` checks any number of extra files/folders per deployment -
  see `config.example.yaml` for the plain-path and labeled-dict forms
  (`type: file|folder|any`, default `any`). All of them must exist (and
  match `type`, if given) for the deployment to pass.
- `--tail-lines N` (or `log_tail_lines` in config.yaml, default 20) includes
  the last N lines of the log in the report regardless of pass/fail, shown
  collapsed in the HTML report. Pass `--tail-lines 0` to omit it.
- The version folder's modification date is read via `os.stat().st_mtime`,
  retried up to 3 times on failure (network paths can be flaky). If it still
  can't be read, the folder check itself doesn't fail because of that alone
  - only if `--expected-date` was actually requested, since then the date
  requirement can't be confirmed either way. `--modified-date YYYY-MM-DD`
  (or `modified_date` in config.yaml) supplies the date directly instead,
  skipping the filesystem read entirely - shown in the report tagged
  `(provided)` to distinguish it from a date actually read off disk.

## HTML report

Pass `--html report.html` to also write a self-contained HTML report (no
external assets, opens/attaches/emails cleanly) alongside the console
output - handy for sharing results with stakeholders.

## Validating one app across multiple servers

Add a `servers:` map to `config.yaml` associating short aliases with real
server hostnames, and use `{server}` as a placeholder anywhere a hostname
appears in a deployment's `apps_folder`, `log_path`, or
`required_paths`/`required_folders` paths:

```yaml
servers:
  prod1: "SRV-PROD-01"
  prod2: "SRV-PROD-02"
  dr: "SRV-DR-01"

deployments:
  - name: MyApp
    apps_folder: "\\{server}\Apps\MyApp"
    log_path: "\\{server}\Logs\MyApp\deploy.log"
    ...
```

Then run one command with the app name and the list of server aliases, and
every server is validated in a single pass:

```
python main.py --deployment MyApp --version 2.4.1 --servers prod1,prod2,dr
```

Each alias produces its own result, labeled `MyApp [alias -> hostname]` in
both the text and HTML report. An alias not present in `servers:` shows up
as a failed result with a clear config error instead of crashing the whole
run. Deployments that don't use `{server}` in their paths are unaffected
and keep validating a single fixed server as before.

## Version and previous-version placeholders

`--version`/`--previous-version` (or `version`/`previous_version` in
`config.yaml`) work the same way `{server}` does: use `{version}` and
`{previous_version}` as placeholders anywhere in `apps_folder`, `log_path`,
`success_pattern`, `error_patterns`, or `required_paths`/`required_folders`,
and they're substituted in before the checks run:

```yaml
deployments:
  - name: MyApp
    apps_folder: "\\{server}\Apps\MyApp"
    log_path: "\\{server}\Logs\MyApp\{version}\deploy.log"
    required_paths:
      - name: "Previous version backup"
        path: "\\{server}\Backups\MyApp\{previous_version}"
        type: "folder"
```

```
python main.py --deployment MyApp --version 2.4.1 --previous-version 2.3.0 --servers prod1,prod2
```

The CLI flags always override `version`/`previous_version` in config.yaml
if both are given; either can also be set purely in config.yaml with no
CLI flag at all. The report header shows `(version 2.4.1, previous 2.3.0)`
when a previous version is set.

## Params file (run without typing flags every time)

Copy `params.example.yaml` to e.g. `params.yaml` and fill in a run's inputs
there instead of on the command line:

```yaml
config: "config.yaml"
deployment: "MyApp"
version: "2.4.1"
previous_version: "2.3.0"
expected_date: "2026-07-24"
tail_lines: 50
servers:
  - prod1
  - prod2
html: "report.html"
```

```
python main.py --params params.yaml
```

Any flag also passed on the command line overrides the same key in the
params file, e.g. `python main.py --params params.yaml --version 2.4.2`
uses `2.4.2` regardless of what the file says - handy for a params file
with everything stable (servers, tail_lines, html path) plus a version
that changes per run.
