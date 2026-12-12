# Changelog

All notable changes to the plugins in this repository. Versions follow [Semantic Versioning](https://semver.org/).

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
