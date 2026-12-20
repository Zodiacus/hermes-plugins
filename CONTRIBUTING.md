# Contributing and development

Issues and pull requests are welcome. Please keep changes small and include tests.

## Setup

You need a working Hermes Agent install (the tests import its packages) and, for the desktop chip tests, Node.js 20
or newer. Nothing else is installed.

```sh
git clone https://github.com/Zodiacus/hermes-plugins.git
cd hermes-plugins
```

## Tools

| Tool | What it does |
|---|---|
| `tools/hpy` | Runs Python with your Hermes install's interpreter and packages: `tools/hpy script.py [args]` or `tools/hpy -m module [args]`. It asks `hermes --print-runtime-command` for the interpreter; set `HERMES_AGENT_DIR` if your Hermes source is not in `~/.hermes/hermes-agent`. |
| `tools/sync_shared.py` | Copies `shared/quota_status.py` into every plugin that uses it (`quota-guard`, `usage-chip`, `routing-context`). `--check` only reports copies that differ (exit 1). Plain Python 3, no Hermes needed. |
| `quota_status.py` (in each plugin) | Also a small command-line tool: prints the current readings. `tools/hpy shared/quota_status.py --refresh` asks the providers now; `--plugin quota-guard` uses that plugin's `providers` setting (default `usage-chip`). Read-only, but it does update the shared cache file. |

## The shared-module rule

Hermes installs a plugin from its subfolder only, so each plugin carries its own copy of `quota_status.py`.
**Edit `shared/quota_status.py`, never the copies**, then run:

```sh
python3 tools/sync_shared.py
```

A test fails while any copy differs from `shared/`.

## Running the checks

From the repository root:

```sh
python3 tools/sync_shared.py --check
tools/hpy -m unittest discover -s tests -v
node --check --input-type=module < usage-chip/desktop/plugin.js
node --test tests/js/test_plugin.mjs
for p in quota-guard usage-chip write-guard routing-context; do hermes plugins validate $p; done
bash -n tripwire/install.sh
systemd-analyze verify tripwire/hermes-tripwire.timer tripwire/hermes-tripwire-failed.service
```

- `tripwire/` is not a plugin. Its scenario suite (`tests/tripwire_scenarios.py`, run by `tests/test_tripwire.py`)
  needs only the standard library: `python3 tests/tripwire_scenarios.py`. Add one scenario per bug fixed. Messages
  must never contain file contents or values, so every new message path needs a scenario with a planted value that
  checks the value is absent.

- The Python tests never contact a provider: provider calls are replaced with fakes, and every test uses a temporary
  Hermes home. One test loads `quota-guard` through Hermes' real plugin loader in a temporary home.
- The Node tests load the shipped `plugin.js` with small stand-ins for the desktop SDK and React. They check logic
  (thresholds, countdowns, time zones, refresh races), not how the chip looks in the app.
- `hermes plugins validate` runs the same admission checks the official plugin catalog uses. It does not run the
  install-time security scan; `tests/test_install_scan.py` does, and fails if `hermes plugins install` would ask for
  confirmation or refuse a plugin.

Run the time-zone-sensitive Node tests in more than one zone when you change time handling, for example
`TZ=Australia/Sydney node --test tests/js/test_plugin.mjs`.

## Rules the code follows

- Output that leaves a plugin (block messages, logs, the dashboard endpoint) uses fixed strings. Never pass raw
  exception text or provider messages through: they can contain account details.
- Numbers from providers are checked: finite, and 0 to 100 for percentages.
- Timestamps without an offset are treated as UTC.
- Hooks must stay fast and must not wait for the network: refreshes run in the background.
- Missing or unreadable quota must never stop running work; for new subagents, follow the documented `strict` rule.
- Only public Hermes APIs (see `hermes_cli/data/plugin_api.json` in Hermes); the validator warns about others.
- Use documentation-only values in examples and tests: IP addresses from `192.0.2.0/24`, host names like `gpu-box`,
  `example.com`. Never include real names, hosts, addresses, paths or keys.

## Release checklist

1. All checks above pass.
2. Bump `version` in the changed plugin's `plugin.yaml` (and `usage-chip/dashboard/manifest.json` for the chip;
   `VERSION` in `tripwire/hermes-tripwire.py` for the tripwire).
3. Add an entry to `CHANGELOG.md`.
4. Tag the release: `git tag -a vX.Y.Z -m "vX.Y.Z"` and push the tag.
