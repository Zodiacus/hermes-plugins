# hermes-plugins

Two small plugins for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that keep subagents from using up
your **Claude**, **Codex** and **Ollama Cloud** subscriptions by accident, and show how much of each you have used.

| Plugin | What it does |
|---|---|
| [`quota-guard`](quota-guard/) | Refuses new subagents on a subscription that is nearly used up, tells running subagents to save their progress and stop at a higher limit, and warns the chat once. Limits are set per subscription and per agent. Also keeps a local token-usage ledger. |
| [`usage-chip`](usage-chip/) | A status-bar chip in the Hermes desktop app with each subscription's session and weekly quota as percent **used**, reset countdowns, and an optional health dot for a local model server. |

The repository contains these two plugins and the small tools used to develop them. It has no skills.

Community plugins, not affiliated with Nous Research. Tested with Hermes Agent 1.0.0 on Linux.

## Contents

- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [How the plugins fit together](#how-the-plugins-fit-together)
- [Several agents (profiles)](#several-agents-profiles)
- [Update and remove](#update-and-remove)
- [Privacy and security](#privacy-and-security)
- [Limitations](#limitations)
- [Repository layout](#repository-layout)
- [Development](#development)

## Requirements

- Hermes Agent **1.0.0 or newer**. No extra Python packages.
- At least one subscription whose quota can be read:
  - **Claude** through the `claude-subscription-directsdk-experimental` plugin, or an `anthropic` OAuth login
    (an Anthropic API key has no quota windows);
  - **Codex** through the `openai-codex` provider;
  - **Ollama Cloud** through the `ollama-cloud` provider, with `OLLAMA_API_KEY` set in Hermes.
- For `usage-chip`: the Hermes desktop app.

Check that Hermes can read your quota before installing:

```sh
hermes usage --provider openai-codex
hermes usage --provider claude-subscription-directsdk-experimental
```

## Install

Install and enable each plugin you want:

```sh
hermes plugins install Zodiacus/hermes-plugins/quota-guard --enable
hermes plugins install Zodiacus/hermes-plugins/usage-chip --enable
```

Run them one at a time. After installing, Hermes shows the plugin's settings and asks `Edit these now? [y/N]`; press
Enter to keep the defaults. It waits for that answer, so other commands pasted along with the install may not run.

Without `--enable`, Hermes asks whether to enable the plugin (or, when it cannot ask, installs it disabled; then run
`hermes plugins enable <plugin>`).

Then start a new chat, and restart long-running Hermes processes so they load the plugins (`hermes gateway restart`
for the messaging gateway; restart the dashboard / desktop backend at a convenient time).
For `usage-chip`, also turn on its desktop part in the desktop app under **Settings, Plugins**; see the
[usage-chip README](usage-chip/README.md#install) if the app is connected to a Hermes on another machine.

Hermes installs from a repository subfolder, so each plugin folder is self-contained. Either plugin works without the
other.

## Quick start

Both plugins work with no settings. They detect which subscriptions an agent uses from its config (main model,
fallbacks, delegation routes, auxiliary models) and from the provider each chat actually uses.

Default limits in `quota-guard` (session window, percent used):

| Subscription | New subagents refused at | Running subagents stopped at |
|---|---|---|
| Claude | 70% | 85% |
| Codex | 70% | 70% |
| Ollama Cloud | not limited | not limited |

Change them per agent, for example:

```sh
hermes config set plugins.entries.quota-guard.settings.limits.Claude.stop 90
hermes config set plugins.entries.quota-guard.settings.limits.Ollama.delegate 80
hermes config set plugins.entries.quota-guard.settings.limits.Codex off
```

All settings are described in each plugin's README:
[quota-guard settings](quota-guard/README.md#settings), [usage-chip settings](usage-chip/README.md#settings).
Settings can also be edited with `hermes plugins config <plugin>` or in the desktop app.

## How the plugins fit together

Both plugins read quota through the same bundled module, `quota_status.py`:

- Claude and Codex through `hermes usage --provider <id> --json`, with the agent's own logins;
- Ollama Cloud through `https://ollama.com/api/balance`, with the agent's `OLLAMA_API_KEY`.

Readings are cached in `<HERMES_HOME>/cache/quota-status/snapshot.json`, shared by both plugins and every Hermes
process of that agent, so the providers are asked once per refresh interval. A cross-process lock keeps two processes
from refreshing at the same time. No model is called.

## Several agents (profiles)

Each Hermes profile is a separate agent with its own config, logins, plugins, cache and logs. Install, enable and
configure the plugins in every profile that should use them, with `-p <profile>`:

```sh
hermes -p work plugins install Zodiacus/hermes-plugins/quota-guard --enable
hermes -p work config set plugins.entries.quota-guard.settings.limits.Claude.delegate 50
```

An agent signed in to a different Claude or Codex account shows and guards that account. Changing an agent's models
(`hermes -p <profile> model`, delegation routes) needs no plugin change: the plugins re-read the config.

## Update and remove

```sh
hermes plugins update quota-guard        # or usage-chip
hermes plugins disable quota-guard       # keep it installed but off
hermes plugins remove quota-guard
```

Removing a plugin leaves its data behind. Delete it by hand if you want:
`<HERMES_HOME>/data/quota-guard/` (log, token ledger) and `<HERMES_HOME>/cache/quota-status/` (cached readings).

## Privacy and security

- Read-only: the plugins never change Hermes config or credentials, and never call a model.
- No credentials are written to disk or returned by the dashboard endpoint. Logs and the chip contain only fixed
  messages, never raw error text from providers.
- Network access: `hermes usage` (which contacts the provider you are logged in to), Ollama's balance endpoint when an
  Ollama provider is used, and the optional local health URL you configure in `usage-chip`.
- Files written, all under the agent's Hermes home: `cache/quota-status/` (readings) and `data/quota-guard/` (log,
  admission lock, token ledger). The ledger holds session ids, model names and token counts, not prompts or replies.
- `quota-guard` is a guardrail against accidental quota use, **not a security boundary**: it acts through Hermes'
  plugin hooks, and an agent has to follow its stop instruction.

See [SECURITY.md](SECURITY.md) to report a problem.

## Troubleshooting

| Symptom | What to check |
|---|---|
| A subagent was refused | The refusal message names the reason. Details: `<HERMES_HOME>/data/quota-guard/guard.log`. |
| "quota reading is being refreshed" | No fresh reading yet (Claude is strict by default). Wait a minute and retry. |
| "quota could not be read" | Run the `hermes usage --provider <id>` command shown in the message; for Ollama, check `OLLAMA_API_KEY`. |
| The chip shows `usage n/a` | Hover it for the reason. `no supported providers`: the agent uses none of the three subscriptions. |
| The chip does not appear | Turn on its desktop part in **Settings, Plugins**; on a remote setup install it on the app's machine too. |
| Print the current readings | Run `python quota_status.py --refresh` from the installed plugin folder, with your Hermes install's Python. |

## Limitations

- Only Claude, Codex and Ollama Cloud quota can be read. Other providers (OpenRouter, OpenAI API, Gemini, ...) are
  never limited or shown.
- `quota-guard` enforces the session window only; the weekly window is shown in the chip but not enforced.
- Tested on Linux only. The code has Windows code paths (for example its file lock) and avoids Linux-only features,
  but Windows and macOS have not been tested yet.
- The desktop chip's code is tested with a stub harness, not inside the desktop app. Please report rendering problems.

## Repository layout

```text
quota-guard/          plugin: limits and ledger (README.md, plugin.yaml, __init__.py, quota_status.py)
usage-chip/           plugin: desktop chip (README.md, plugin.yaml, dashboard/, desktop/, quota_status.py)
shared/quota_status.py  source of the quota module copied into both plugins
tools/hpy             run Python with your Hermes install's interpreter (for tests)
tools/sync_shared.py  copy shared/ modules into the plugins, or check the copies (--check)
tests/                Python tests (unittest) and tests/js/ (Node test runner)
```

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for running the tests, the shared-module rule and the release checklist.
Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

MIT, see [LICENSE](LICENSE).
