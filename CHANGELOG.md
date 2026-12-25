# Changelog

All notable changes to the plugins in this repository. Versions follow [Semantic Versioning](https://semver.org/).

## 1.3.0 (2026-12-25)

### quota-guard 1.1.0

- Apply the existing delegation and stop limits to weekly usage on Codex plans without a session window. A fresh
  reading must have a null session value, no session reset and a valid weekly percentage.
- Weekly-only Codex readings satisfy strict mode without missing-reading warnings or forced refreshes. Refusal,
  stop and chat messages name the weekly window.
- A valid session reading still takes precedence. Claude and Ollama limits still use only session readings.
- No new settings or shared-cache changes.

## 1.2.0 (2026-12-19)

One new optional tool. The four plugins are unchanged.

### tripwire 1.0.0 (new, not a plugin)

- A root-owned systemd timer that checks, every 5 minutes:
  - the Hermes settings, keys file, plugins, cron jobs, hooks, launchers and Python startup files
  - the Hermes source code and packages, including compiled `.pyc` and `.so` files
  - SSH login files, shell and git startup files, user services and the crontab
- Changes are reported by Telegram from a separate bot whose token only root can read, so the agent cannot delete or
  fake alerts. Messages give names and counts, never values.
- Changes are kept until an alert has been delivered, even if they are reverted or the file becomes unreadable.
  Unreadable groups, slow scans and crashes are reported too.
- Race-safe reading: no symlink is followed on the way to a file, and every file is read through one descriptor that is
  checked before and after. It never executes what it watches. Runs in a systemd sandbox with read-only file access.
- `install.sh` (install, reinstall, `--uninstall`), 56 scenario tests (`tests/tripwire_scenarios.py`), and full
  documentation in [tripwire/README.md](tripwire/README.md).

## 1.1.2 (2026-12-12)

### routing-context 1.0.1

- Fix: with the 1.0.0 instruction, a small local model answered NONE to most messages, so the keyword rewrite rarely
  helped. Clearer default instruction, a new `rewrite.system_prompt` setting to describe your own notes, and answers
  that read like prose are discarded instead of searched.

## 1.1.1 (2026-12-12)

### write-guard 1.0.1

- Fix: `hermes plugins install` refused write-guard 1.0.0. Its security scan mistook a file-name pattern in the code
  for a shell environment dump. The pattern is reordered (same matches); a new test runs that scan on every plugin.

## 1.1.0 (2026-12-12)

Two new plugins. `quota-guard` and `usage-chip` are unchanged (still 1.0.0).

### write-guard 1.0.0

- No model may run Hermes admin commands (`hermes config set`, `plugins install/enable/...`, `model`, `auth`,
  `update`, ...) or write the agent's `config.yaml`, `.env`, `auth.json` or the plugin's own folder; also the same
  files of every other profile under the same Hermes root, so one agent cannot loosen another's guard.
- Untrusted models may not change skills, memory, scripts, plugins, cron jobs, `SOUL.md` or folders you list in
  `protected_paths`, in their own profile or any other. Optional `draft_dirs` (new files only) and `append_files`
  (patch only).
- Trust per model name with `trusted_models` patterns (`{version}` matches only version numbers, so `-mini`/`-lite`
  variants are not trusted); default: only the agent's main model. Trust follows the model that actually answered,
  so a fallback to a cheaper model loses it.
- Settings reload when `config.yaml` changes; no restart needed.

### routing-context 1.0.0

- Adds a short block before each turn: quota percent used (same shared module and cache as `quota-guard` and
  `usage-chip`), an optional route hint matched on the message, and optional cited search hits from Markdown notes
  folders and selected skills (local SQLite FTS5 index).
- Never waits on the network by default; the optional keyword rewrite against your own endpoint runs in the
  background unless you set `rewrite.wait_seconds`.

## 1.0.0 (2026-12-11)

First public release.

### quota-guard 1.0.0

- Refuses new subagents on Claude, Codex or Ollama Cloud at a configurable session percent used, and tells running
  subagents to save their progress and stop at a second limit. One warning per chat at the stop limit.
- `limits` setting per subscription (`delegate`, `stop`, `strict`), merged over defaults (Claude 70/85, Codex 70/70,
  Ollama not limited).
- Routes are classified by provider first, then by model name for custom endpoints. Each Claude login is checked
  against its own reading.
- Follows Hermes' delegation rules: the `advanced-delegation` model map, `delegation.provider` / `model` / `base_url`,
  and inheritance from the parent session.
- At most one Claude subagent at a time (optional), coordinated across processes.
- Rotating local token-usage ledger (optional).

### usage-chip 1.0.0

- Desktop status-bar chip: session and weekly percent used per subscription, reset times and countdowns, configurable
  warning colors and time zone, optional local server health dot.
- Read-only dashboard endpoint `GET /api/plugins/usage-chip/usage` returning only fixed or validated values.
- Names the cause when a login can never report quota (no login, API-key login, no Ollama key).
