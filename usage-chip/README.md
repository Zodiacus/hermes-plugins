# Usage chip

A Hermes desktop status-bar chip for subscription quotas. Each provider shows
**session/week percent USED**, not remaining. Hover for a per-provider table,
reset clock times and live countdowns, allowlisted status notes, and the age of
the readings. Yellow/red warn at configurable thresholds. An optional local
server indicator shows **up**, **DOWN**, or **status unknown**.

Example, in the status bar: `Claude 33/63   Codex 9/6   Ollama 0/18` (session/week
percent used), each colored by its own level. The tooltip lists each subscription with
its reset times. Click the chip to refresh.

## Why it exists

With three subscriptions, each with a session and a weekly window, the only way to know how much was left was to
ask the agent or run `hermes usage` per provider. The chip keeps all of them visible while you work, so you can
see before starting a big job (or before the agent starts subagents) that one subscription is nearly used up, and
move the work to another one. It shows percent **used** for every provider, the same direction everywhere, because
mixing "used" and "remaining" numbers was easy to misread.

## Install

Requires Hermes 1.0.0 or newer and the Hermes desktop app for the chip. Install
and enable the unified package on the machine serving your Hermes dashboard:

```sh
hermes plugins install Zodiacus/hermes-plugins/usage-chip --enable
```

When it asks `Edit these now? [y/N]`, press Enter to keep the defaults (you can change them later).

The agent half intentionally registers no tools or hooks; it makes the package
loadable. The dashboard half exposes `GET /api/plugins/usage-chip/usage`.
There is no dashboard tab: its API supplies the desktop half.

**The desktop half is opt-in.** Open **Settings -> Plugins** in the desktop app
and enable **Usage chip**. It contributes to `statusBar.right`; shells without
a visible status strip may place these contributions in the System popover.

**Remote gateway:** the backend belongs on the gateway, but the desktop half
must be installed on the **machine running the app**, not only on the gateway.
Install the same package there, or copy this package's `desktop/plugin.js` to
`<app Hermes home>/desktop-plugins/usage-chip/plugin.js` using the folder revealed
in Settings -> Plugins. Enable it there. The UI uses the attached dashboard's
namespaced API; no local copy of the gateway's credentials is needed. If a
mounted backend needs a restart after an upgrade, restart the dashboard at a
convenient time, not during an active conversation.

## Settings

All values are under `plugins.entries.usage-chip.settings`. Settings are read
on each API request. The examples below are commands to run yourself; replace
the documentation health URL with your own endpoint.

| Key | Default | Meaning |
| --- | --- | --- |
| `providers` | `[]` | Auto-detect supported providers routed by Hermes. An explicit list of IDs or `{id, label}` objects sets selection and display order. |
| `local_label` | `""` | Health indicator label; empty means `Local server`. |
| `local_health_url` | `""` | Empty hides the local indicator. Otherwise HTTP 200 means up; a failed request means DOWN. |
| `timezone` | `""` | IANA zone; empty uses Hermes' `timezone` config, then the viewer's local zone. Invalid zones are ignored. |
| `warn_session` | `70` | Session percent used that turns yellow. |
| `warn_week` | `80` | Weekly percent used that turns yellow. |
| `red` | `90` | Either window turns red at this percentage (red takes precedence). |
| `refresh_minutes` | `5` | Shared-cache maximum age in minutes. The UI polls every five minutes; clicking always forces a check. |

```sh
hermes config set plugins.entries.usage-chip.settings.providers '["openai-codex", "anthropic", "ollama-cloud"]'
hermes config set plugins.entries.usage-chip.settings.local_label 'gpu-box'
hermes config set plugins.entries.usage-chip.settings.local_health_url 'http://192.0.2.10:8080/health'
hermes config set plugins.entries.usage-chip.settings.timezone 'Europe/Paris'
hermes config set plugins.entries.usage-chip.settings.warn_session 70
hermes config set plugins.entries.usage-chip.settings.warn_week 80
hermes config set plugins.entries.usage-chip.settings.red 90
hermes config set plugins.entries.usage-chip.settings.refresh_minutes 5
```

For custom labels, for example:

```sh
hermes config set plugins.entries.usage-chip.settings.providers '[{"id":"openai-codex","label":"Coding"}]'
```

Set `providers` back to `'[]'` for automatic detection. Set `local_health_url`
to `'""'` to hide the local indicator, or `timezone` to `'""'` to restore its
fallback behavior. Thresholds must be finite numbers in 0–100; invalid values
use the defaults. `refresh_minutes` must be finite and nonnegative (0 disables
cache reuse on normal requests).

## Data and failure behavior

- Claude subscription and Codex quota windows come from the public
  `hermes usage --provider <id> --json` command. Auto-detection recognizes
  `claude-subscription-directsdk-experimental`, `anthropic`, `openai-codex`, and
  `ollama-cloud`. Explicit unknown IDs are tried through `hermes usage`.
- Ollama Cloud uses `https://ollama.com/api/balance` with `OLLAMA_API_KEY` from
  Hermes' environment/secrets configuration. Included remaining percentages
  are converted to percent used; purchased balance is an allowlisted note.
- The vendored `quota_status.py` shares the active Hermes home's
  `cache/quota-status/snapshot.json` with **quota-guard**. No inference calls,
  no separate polling daemon. A cross-platform lock coordinates refreshes.
- Reset instants without an offset are treated as UTC, then converted in the
  viewer. Clock and countdown use the same instant, with remaining units
  rounded up. A passed deadline says `due ..., unconfirmed`, never claims a
  reset happened. Countdown labels tick every 30 seconds.
- A provider whose latest check failed shows `n/a`, even if older readings
  exist. Other providers still show their current checks. `fetched` is the
  maximum check time of that displayed snapshot, not the time of a cache hit.
- If every provider fails, the API returns previous good readings with
  `fallback: true` and a fixed error, or a fixed error alone if none ever
  succeeded. Fallback timestamps stay at the original good check times.
  The UI never accepts fallback as live: it retains its last live snapshot,
  shows a failure notice and marks local health unknown. A cached repeat
  cannot clear that failure. Readings older than 15 minutes are marked stale.
- With no supported providers configured or detected, the chip shows `n/a`
  with `no supported providers`; configure a supported route or an explicit list.
- A provider that can never report quota is named with its cause: `no login
  configured`, `no quota windows for this login` (an Anthropic API-key login;
  Anthropic reports limits only for OAuth logins), or `no API key configured`
  (Ollama). Any other failure shows `quota check failed`.
- Automatic detection lists every configured Claude, Codex and Ollama Cloud
  provider. Two Claude routes (DirectSDK and `anthropic`) can be two logins, so
  both are shown, as `Claude` and `Claude (anthropic)`. To show only one, set
  an explicit `providers` list.

## Privacy

Read-only quota and health requests: no model calls, no quota consumption by
inference, no configuration or credential changes. The cache stores readings,
not credentials. The dashboard never returns secrets, health URLs, raw
exceptions or arbitrary provider messages. Only configured provider IDs/labels,
a configured local label, a validated timezone, finite numeric readings,
normalized reset times and allowlisted status/error strings are returned.
The optional health URL is contacted by the backend; configure only a trusted
endpoint you intend it to check. Do not put credentials in labels or URLs.

## Development checks

From the repository root:

```sh
python3 tools/sync_shared.py --check
tools/hpy -m unittest discover -s tests -v
node --check --input-type=module < usage-chip/desktop/plugin.js
node --test tests/js/test_plugin.mjs
```

The Node harness uses temporary SDK/React stubs and exercises the shipped
module, including refresh races and remount persistence; it is not an Electron
visual/contrast test. Shared-module changes belong in `shared/quota_status.py`,
then `python3 tools/sync_shared.py` updates both plugin vendors.
