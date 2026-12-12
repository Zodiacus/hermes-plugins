# write-guard

A self-contained Hermes plugin that reserves administration for the owner and
limits which models can change durable content. Version 1.0.0, MIT.

The principle: **block what cannot be undone; keep recoverable work recoverable**.
Configuration, credentials and the guard itself are owner-only. Durable agent
content gets a separate model trust gate. Keep your skills, memories, scripts,
notes and other durable folders in git, review changes, and keep backups so you
can undo mistakes. This plugin is a tool-call guard, **not a security sandbox**.
It does not enforce a general spending, network or deployment policy.

## Why it exists

The author first had every durable change (notes, skills, memory, scripts) reviewed by a second model before it
landed. It worked, but it was complicated, used a lot of quota (in one session 25 of 27 proposed edits were
rejected), and was a chore to watch. It was replaced by a simpler rule: **block only what can't be undone, and undo
the rest from git.** Settings, credentials and plugin changes can't be safely undone after the fact (an agent could
switch off its own guard, raise its own limits or change its model), so only the owner may change them. Ordinary
writes are recoverable, so instead of reviewing each one, the guard limits *who* may write: models with a good track
record in those reviews write directly, everything else can only leave drafts, and a periodic review of the git
history catches mistakes.

## Install and disable

Run this yourself in your terminal:

```sh
hermes plugins install Zodiacus/hermes-plugins/write-guard --enable
```

When installation asks `Edit these now? [y/N]`, press **Enter** to keep the defaults.
Start a new Hermes session to load the enabled plugin.

**IMPORTANT:** once enabled, the agent cannot change plugins/configuration or
run matching administration commands, even when its model is trusted. You, the
owner, must run plugin and configuration commands yourself. This also keeps an
agent from widening its own trust: settings live in `config.yaml`, which is
owner-only. This guarantee applies to the covered tool paths, not arbitrary
script execution (see Known gaps).

Disable it yourself, then start a new session:

```sh
hermes plugins disable write-guard
```

Disabling is an owner CLI operation; the agent's attempt to run that command is
blocked. Nothing here requires installing a shared module or another plugin.

## What is protected

### Rule 1: every model

The running profile's `config.yaml`, `.env`, `auth.json`, this plugin's own
install folder, and any `owner_paths` are owner-only. `write_file`, `patch`
(including V4A Add/Update/Delete and Move to headers), and matching shell writes
are blocked. Copying an owner file **out** with `cp` is allowed; copying **in**,
redirection, `tee`, in-place `sed`, and recognized inline interpreter writes
are blocked. This is write protection, not confidentiality protection.

The same files of **every other profile** under the same Hermes root are
owner-only too (`<root>/config.yaml`, `<root>/profiles/<name>/config.yaml`,
`.env`, `auth.json`, `plugins/write-guard/`), including profiles created later,
so an agent in one profile cannot loosen another profile's guard.

With `block_admin_commands: true`, shell commands matching these forms are
blocked for every model:

- `hermes config set|edit|unset|reset|migrate`
- `hermes plugin[s] enable|disable|install|uninstall|remove|update|add`
- `hermes model`, `update`, `auth`, `login`, `logout`, `setup`, `uninstall`
- `hermes curator unlock`

Read commands such as `hermes config show` and `hermes plugins list` are not
blocked by the administration regex.

### Rule 2: untrusted models

By default, the running profile's `skills`, `memories`, `scripts`, `plugins`,
`cron`, `SOUL.md` and `hermes-agent`, plus any `protected_paths`, may only be
changed by trusted models. Untrusted models cannot change them using file tools
or matching shell commands. Shell checks recognize absolute, `~`, `$HOME`,
`${HOME}`, profile-relative path references, and the explicit `workdir`.
Those Hermes folders are also protected in every other profile under the same
root (turn all of this off with `protect_hermes_dirs: false`).
The shell heuristic is conservative: even `cp` **out of protected content** is
blocked for untrusted models. Reads such as `cat` and `git status` are allowed.

Untrusted models also cannot use `skill_manage` or `memory`, nor mutate cron
jobs using `cronjob` / `cronjob_manage`. Cron tool read actions are `list`, `get`,
`show`, `status`, `history`, `runs`; unknown or missing actions are refused.
Shell forms `hermes cron create|add|edit|update|pause|resume|remove|delete|rm|run|enable|disable`
are blocked. These tool/cron guards remain enabled even if
`protect_hermes_dirs` is false.

Two optional exceptions apply to untrusted models:

- `draft_dirs`: **NEW files only**, via `write_file` with an absolute path. No
  overwrite, existing symlink, directory replacement, `patch`, or matching shell
  writes. A trusted model can review and promote the draft.
- `append_files`: `patch` in **replace mode only** (the tool's default mode is
  accepted). Never `write_file`, V4A mode, or an unknown mode. Despite the name,
  this is not semantic append-only enforcement: a replace-mode patch can change
  existing text. Choose exception files accordingly.

Owner-only rules win over both exceptions. Draft directory restrictions take
precedence if an append file also lies inside a draft directory. Untrusted file
writers must supply literal absolute paths, even outside protected content;
`~/notes/file.md` is not accepted as an absolute tool path. Settings, in contrast,
accept `~` and paths relative to the running Hermes home. All configured paths
are resolved with `realpath`.

### Trust follows the actual response

`pre_llm_call` records a session's model; `post_api_request` overrides it with
the model that actually responded, so fallbacks can lose **or gain** trust.
Session identities and settings caches are isolated by profile. Unknown session
models and background review forks are always untrusted.

Model names are lowercased; provider prefixes such as `provider/` and trailing
context suffixes such as `[1m]` are removed. Matching is against the **whole
name**, not a substring. In configured patterns, `{version}` matches a digit
followed by digits, dots or dashes only. It cannot absorb `-mini`, `-lite` or
`-flash` variants. All other pattern characters are literal, not regex or globs.

**Default:** an empty `trusted_models` list trusts exactly the running profile's
main model: `model.default`, or `model` when it is a string, after normalization.
It does not trust an entire model family. If no main model is configured, no
model is trusted. A nonempty list replaces this default.

Internal policy errors fail closed for untrusted/unknown models and background
reviews. Previously trusted models may fail open only for non-owner operations.
Owner-only checks still run with the last successfully loaded policy for that
profile, or built-in owner defaults if none is cached. If configuration cannot
be read, only that same profile's cached policy can establish trust; without
one, guarded calls fail closed.

## Settings

All settings are in `plugins.entries.write-guard.settings` in the running
profile's `config.yaml`. The owner runs the examples below. Lists use JSON
syntax inside shell single quotes. Settings reload when `config.yaml` changes;
no session restart is needed for settings edits. Enabling/disabling the plugin
itself still requires a new session.

| Setting | Default | Meaning |
| --- | --- | --- |
| `block_admin_commands` | `true` | Block matching administration shell commands for all models. |
| `owner_paths` | `[]` | Additional owner-only files/directories. Cannot remove built-in owner protection. |
| `protect_hermes_dirs` | `true` | Protect the built-in Hermes content paths from untrusted file/shell writes. |
| `protected_paths` | `[]` | Additional durable content paths for trusted models only. |
| `draft_dirs` | `[]` | Create-only draft directories for untrusted file writers. |
| `append_files` | `[]` | Replace-mode patch exceptions for untrusted models. |
| `trusted_models` | `[]` | Whole-name patterns; empty means exactly the configured main model. |
| `log` | `true` | Append blocked-call diagnostics to the active profile's log. |

Examples for every setting (choose your own paths and policy):

```sh
hermes config set plugins.entries.write-guard.settings.block_admin_commands true
hermes config set plugins.entries.write-guard.settings.owner_paths '["~/notes/owner-only"]'
hermes config set plugins.entries.write-guard.settings.protect_hermes_dirs true
hermes config set plugins.entries.write-guard.settings.protected_paths '["~/notes"]'
hermes config set plugins.entries.write-guard.settings.draft_dirs '["~/notes/drafts"]'
hermes config set plugins.entries.write-guard.settings.append_files '["~/notes/suggestions.md"]'
hermes config set plugins.entries.write-guard.settings.trusted_models '["claude-opus-{version}", "claude-sonnet-{version}", "gpt-{version}-sol"]'
hermes config set plugins.entries.write-guard.settings.log true
```

The model list above is **an example only**, not the shipped default. Restore
main-model-only trust with:

```sh
hermes config set plugins.entries.write-guard.settings.trusted_models '[]'
```

### Profiles

Every path, model default, settings cache, session model and block log belongs
to the **running profile**, not necessarily the default profile. The home is
resolved through `hermes_constants.get_hermes_home()` when available, then
`HERMES_HOME`, then `~/.hermes`.

For example, the owner manages the `work` profile with:

```sh
hermes -p work plugins install Zodiacus/hermes-plugins/write-guard --enable
hermes -p work config set plugins.entries.write-guard.settings.protected_paths '["~/notes"]'
hermes -p work plugins disable write-guard
```

Relative settings paths such as `drafts` are relative to that profile's Hermes
home, not your shell's current directory. `~/notes` always refers to the operating
system user's notes directory. Protecting a folder in one profile does not
configure another profile.

## Logs and troubleshooting

Blocks append to `<HERMES_HOME>/data/write-guard/blocks.log` (normally
`~/.hermes/data/write-guard/blocks.log` for the default profile). Entries contain
the model, tool, a bounded target/command excerpt and reason, with newlines
escaped. Treat this local log as potentially sensitive; it is not rotated.
`log: false` stops new entries. An unwritable log never turns a refusal into an
allow.

- **No effect:** confirm the plugin is enabled in the intended profile and start
  a new session. Settings changes reload live, but hooks must first be loaded.
- **Trusted model refused:** owner-only operations are refused for all models.
  Otherwise check the actual fallback model and whole-name patterns. Background
  review is intentionally untrusted regardless of model.
- **Draft refused:** use a literal absolute path, a fresh filename under a
  configured draft directory, and `write_file`, not `patch`. No draft directories
  are enabled by default; a draft can always be included in the reply instead.
- **Patch refused:** an append exception accepts replace mode, not V4A patch
  mode. Every target and move destination is checked, not just the first file.
- **Internal policy error:** the owner should check YAML and setting types
  (booleans and lists of nonempty strings), correct configuration, then retry.
  Unknown/untrusted callers remain blocked while policy cannot be evaluated.
- **Cannot disable from chat:** expected. Run `hermes plugins disable write-guard`
  yourself in a terminal, using `-p work` if appropriate.

## Known gaps

- Shell commands are matched by patterns, **not sandboxed**. Aliases, wrapper
  scripts, alternate command forms, variable construction, escaping and indirect
  paths can bypass matching; conservative matches can also refuse safe commands.
  Do not treat these regexes as an adversarial security boundary.
- Files written by scripts or `execute_code` are **not seen** as individual file
  writes. An inline interpreter command may match the shell heuristic, but
  arbitrary code execution, tool batches/dispatchers, external tools and other
  file-writing tools are not comprehensively inspected. Only the listed direct
  tool calls are guarded.
- Path resolution and draft existence checks happen before execution; they do
  not eliminate filesystem races. `realpath` does not provide OS isolation.
- Profiles are found by the standard layout (`<root>/profiles/<name>`). A Hermes
  home kept elsewhere is not known to other profiles: add it to `owner_paths` /
  `protected_paths` if needed. There is no cross-machine enforcement.
- Read access, exfiltration, spending and external side effects are outside this
  plugin's scope. Use least-privilege credentials, OS/container boundaries and
  backups where a stronger guarantee is required.
