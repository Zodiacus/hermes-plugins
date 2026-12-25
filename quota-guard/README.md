# quota-guard

A Hermes plugin that helps prevent **accidental subscription quota burn** by subagents. It is a guardrail, not a
security boundary: anything that bypasses Hermes' plugin hooks is outside its control.

## Why it exists

Written instructions such as "avoid heavy Claude work above 70% of the session" did not hold up. In one hour on the
author's setup, a Claude session went from 1% to 100% used: two subagents were started without a route and inherited
the main Opus model, another was put on Opus on purpose for a mixed job, and nothing checked quota before each new
worker started. The limit was real (a worker got HTTP 429), and the rest of that session window was lost. The guard
turns the rules into checks Hermes runs before every subagent starts: a route must be chosen, a subscription
near its limit refuses new work, running workers are told to save their progress and stop, and at most one Claude
worker runs at a time. The token ledger was added to see afterwards where the quota actually went.

## Install and enable

Requires Hermes 1.0.0 or newer. The plugin folder is self-contained; no other plugin is required.

```sh
hermes plugins install Zodiacus/hermes-plugins/quota-guard --enable
```

When it asks `Edit these now? [y/N]`, press Enter to keep the defaults (you can change them later).

Start a new Hermes session after enabling it, and restart long-running Hermes processes (`hermes gateway restart`;
the dashboard / desktop backend at a convenient time).
Each profile (agent) has its own settings: install, enable and configure it in every profile that should use it,
e.g. `hermes -p work plugins install Zodiacus/hermes-plugins/quota-guard --enable`.

## What it does

Limits are **session percent used** (the short window, e.g. 5 hours), per subscription. For **Codex plans without a
session window**, the same limits apply to the weekly percent used instead. This requires a fresh reading with a
null session value, no session reset, and a valid weekly percentage (0–100). A valid session value always takes
precedence, even when the weekly percentage is higher. Reaching the number counts.

| Subscription | New subagents refused at | Running subagents stopped at | No fresh reading yet |
|---|---|---|---|
| Claude | 70% | 85% | refuse (and refresh) |
| Codex | 70% | 70% | allow, log a warning |
| Ollama Cloud | not limited by default | not limited by default | allow |

- **New subagents:** a `delegate_task` spawn whose route draws on a subscription at or above its `delegate` limit is
  refused with a short reason.
- **Running subagents:** at the `stop` limit, the subagent's next tool call is blocked with an instruction to write its
  progress into its final answer and stop. This is not a hard kill; a request already in flight finishes.
- **Chat warning:** a chat (any platform except subagents) whose own model draws on a subscription at or above its
  `stop` limit gets one warning per session. Its tool calls are not stopped.
- **One Claude subagent at a time** (`one_claude_worker`, on by default): at most one Claude task per call, and no new
  Claude subagent while another was admitted in the last 3 minutes or is still active (checked read-only in the
  profile's `state.db`). A database error refuses rather than assumes the slot is free.
- **Always allowed:** `delegate_task` control actions (list, steer, stop, continue), and sessions on the `oneshot`,
  `cron` and `scheduler` platforms (also excluded from the ledger).
- **Token ledger** (`ledger`, on by default): one JSON line per API request with time, session id, platform,
  provider, model and token counters. No prompts or responses.

### Which subscription a route uses

The delegation routes are read from the profile's config on every spawn, so model changes apply at once.

- `delegation.backend: model_map` (advanced-delegation plugin): each task's `option` names a route in
  `delegation.backends.model_map.options`. By default every task must name one (`require_option`); unknown options are
  refused. With `require_option: false`, a task without an option uses the model-map `default`, else the parent's route.
- Default backend: the `delegation` section, read the way Hermes reads it. `provider` set: that provider. `base_url`
  without a named provider (or with its own `api_key`): a custom endpoint. Neither: the child keeps the parent
  session's provider, with `delegation.model` if set, else the parent's model.
- Other backends cannot be classified: delegation is allowed and a warning is logged once.

The provider id decides: `claude-subscription-directsdk-experimental` and `anthropic` are Claude, `openai-codex` is
Codex, `ollama-cloud` is Ollama, any provider id containing `claude` is Claude. Other named providers (OpenRouter,
OpenAI API, Gemini, ...) are not these subscriptions and are never limited. Only routes without a provider, on `auto`,
or on a `custom` endpoint, are judged by model name (`claude*` is Claude, `gpt-<digit>*` and `codex*` are Codex).

A route on a tracked provider is checked against **that provider's own reading**, so two Claude logins (DirectSDK and
`anthropic`) are limited separately. A route judged by model name (e.g. a custom endpoint serving `claude-*`) is
checked against the highest reading of that subscription. A reading at or over the limit always refuses, even when
another reading is missing.

## Settings

Settings live in each profile's config under `plugins.entries.quota-guard.settings`, and can also be edited in the
desktop app (Settings, Plugins) or with `hermes plugins config quota-guard`. They are re-read within 30 seconds.

### `limits`

Per subscription: `delegate` (refuse new subagents), `stop` (stop running subagents, warn the chat), both as session
% used or `off`. For Codex without a session window, the same numbers apply to the weekly % used; no extra setting
is needed. `strict` (`true`) refuses new subagents while no fresh reading exists; a valid, fresh weekly-only Codex
reading satisfies it. `strict` works on its own, also with `delegate: off`. Your entries are merged over the
defaults, field by field:

```yaml
plugins:
  entries:
    quota-guard:
      settings:
        limits:
          Claude: {stop: 90}           # keep delegate 70, change stop
          Codex: off                   # no Codex limits in this profile
          Ollama: {delegate: 80, stop: 90}
```

The same from the command line:

```sh
hermes config set plugins.entries.quota-guard.settings.limits.Claude.stop 90
hermes config set plugins.entries.quota-guard.settings.limits.Codex off
hermes config set plugins.entries.quota-guard.settings.limits.Ollama.delegate 80
```

Subscription names are Claude, Codex and Ollama (any letter case). A subscription with no entry and no default is
never limited. Invalid entries are logged once in `guard.log` and the default for that part stays in force.

### Other settings

| Key | Default | Effect |
|---|---|---|
| `one_claude_worker` | `true` | One Claude task per call plus the cross-process reservation and active-worker check. |
| `require_option` | `true` | With the model_map backend, every task must name an option. |
| `max_age_minutes` | `20` | A reading older than this is not used (positive number). |
| `refresh_minutes` | `10` | How often readings are refreshed in the background (positive number). |
| `ledger` | `true` | Write the token ledger. |
| `providers` | `[]` | Provider ids to read (or `{id, label}` mappings). Empty = detected from the config, plus the provider a session is actually using (e.g. after `/model`). |

## Where quota data comes from

The bundled `quota_status.py` reads:

- Claude and Codex with `hermes usage --provider <id> --json`, using the profile's own logins;
- Ollama Cloud from `https://ollama.com/api/balance` with the profile's `OLLAMA_API_KEY`.

Which ones are read is detected from the profile's config (main model, fallbacks, delegation routes, auxiliary
models), or set with `providers`. Readings are cached in `<HERMES_HOME>/cache/quota-status/snapshot.json`, shared with
the [usage-chip](../usage-chip/) plugin. Each chat turn schedules a background refresh when the readings are older
than `refresh_minutes`; the hook itself never waits for the network. No model is called and no credential is stored.

A provider that can never report quota cannot be guarded: its limits are skipped and a warning is logged once. That
is only the case for three causes: no login configured for it, an Anthropic API-key login (Anthropic reports limits
only for OAuth logins), and no Ollama API key. Anything else (a timeout, a provider error, unknown output) counts as a
failed check: the `strict` rule applies, and after a failed check the next one is made at most every 2 minutes,
however often agents retry. Running subagents are never stopped for lack of data.

To refresh and print the readings by hand, run the helper with the Python of your Hermes install, from the installed
plugin folder:

```sh
python quota_status.py --plugin quota-guard --refresh
```

## Files

Under the profile's `<HERMES_HOME>/data/quota-guard/`: `guard.log` (fixed messages, never error text),
`claude-admission.json` and `admission.lock` (admission coordination), `ledger.jsonl` (rotated to `ledger.jsonl.1`
at 5 MB) and `ledger.lock`. Session ids and model names in the ledger may still be private; review before sharing.

## Limits of this plugin

- Weekly quota is enforced only for Codex without a session window. Claude and Ollama always require a session
  reading. An invalid session value, or a null value with a session reset, is a missing reading, not a weekly-only
  plan. When a valid session value exists, the weekly percentage is not enforced.
- Only Claude, Codex and Ollama Cloud can be read. Other providers are never limited.
- Session and warning state lives in each Hermes process. Readings can change between refreshes, and a subagent
  admitted just under a limit can push usage past it.
- An agent must follow the stop instruction; nothing is killed.

## Development

From the repository root: `python3 tools/sync_shared.py --check` and `tools/hpy -m unittest discover -s tests -v`.
The tests stub all provider requests and also load the plugin through Hermes' real plugin loader in a temporary
Hermes home.
