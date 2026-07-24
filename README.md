# Deployment Validator

Checks two things after a deployment, so you don't have to do it by hand:

1. **Logs** - the log file contains a success line, with no error lines after it.
2. **Apps folder** - a subfolder named after the version number exists under
   the deployment's Apps folder on `\\serverName`.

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
python main.py --list
```

Exit code 0 = all checks passed, 1 = something failed or a path was
unreachable (e.g. not connected to VPN / `\\serverName` not reachable).

## Notes

- `log_path` can point to a specific file, or a folder - if it's a folder,
  the newest `*.log` file inside is used.
- `success_pattern` / `error_patterns` are regex, case-insensitive.
- The folder check looks for an exact match: `apps_folder/<version>`.
