# Security

## Reporting a problem

Please report security problems privately with GitHub's **Report a vulnerability** button on the repository's
**Security** tab. Do not include API keys, tokens or account details in a report or an issue; describe the problem and
how to reproduce it with placeholder values.

## What the plugins do and do not do

- They read quota only. They never change Hermes config, credentials or other plugins, and never call a model.
- Credentials stay with Hermes: Claude and Codex quota is read by running `hermes usage`, and the Ollama API key is
  read from Hermes' environment and sent only to `https://ollama.com/api/balance` (redirects are refused, so the key
  is never re-sent elsewhere).
- Nothing secret is written to disk or returned by the dashboard endpoint. Logs, block messages and the endpoint use
  fixed strings and validated numbers only.
- `tripwire` (optional, not a plugin) runs as root with read-only file access and never executes what it watches.
  Its bot token is readable by root only and never appears on a command line. Its messages contain names and counts,
  never values. It detects changes; it does not prevent them, and it does not notice reads. Details:
  [tripwire/README.md](tripwire/README.md#privacy-and-security).
- `quota-guard` is a guardrail against accidental quota use, not a security boundary. It acts through Hermes' plugin
  hooks; code that bypasses those hooks is outside its control, and an agent has to follow its stop instruction.
