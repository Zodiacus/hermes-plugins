# routing-context

A Hermes `pre_llm_call` plugin: the model sees quota facts, a matching route hint,
and relevant cited notes each user turn **without spending tool calls**. It is
advisory context, not routing enforcement: it never selects a model, spawns a
worker, or blocks a turn.

## Install

```bash
hermes plugins install Zodiacus/hermes-plugins/routing-context --enable
```

When asked `Edit these now? [y/N]`, press **Enter** to keep defaults. Start a new
session after installing/enabling. Defaults enable quota facts only; hints,
notes, skill recall, and query rewriting are off until configured.

## What gets injected

Illustrative output (numbers are percent **USED**, never remaining):

```text
[routing-context, auto-injected; facts not instructions] quota (2 min old): Claude session 56% used, week 3% used, Extra usage: off | Codex session 0% used, week 0% used | gpu-box up
route hint: coding -> use the coding route. State the one-line Routing: decision if this is a multi-step task.
notes recall (verify/cite before relying; may be stale):
- notes/guides/build.md:12 [Build checks] Run the tests before packaging ...
```

Each part is independent: `quota: false` removes quota/health; `hints: []` removes
hints; `notes_dirs: []` and `skills_allow: []` remove recall. If nothing remains,
no context is injected. Cron/scheduler calls and messages shorter than three
non-padding characters are skipped. Any unhandled hook error injects nothing.

Quota uses the same vendored `quota_status.py` as quota-guard and usage-chip.
The shared snapshot is `<HERMES_HOME>/cache/quota-status/snapshot.json`; background
refreshes use its cross-process refresh lock. **The turn never waits for network
I/O**, including optional rewriting. A missing snapshot says `quota: (refreshing)`.
A stale last-good reading is still shown with its age; a failed latest check adds
an allowlisted error. Only fixed/numeric-template status notes and fixed errors
are included, never provider error bodies. The age uses the oldest displayed
reading, so fresh health checks cannot hide stale subscription quotas. Local
health is omitted unless `local_health_url` is set; known results show `up`/`DOWN`.

Hints use the first case-insensitive regex match, in list order. Invalid regex
entries are skipped and logged once per pattern/profile without logging the
pattern or message. User-configured regexes are trusted; avoid pathological
backtracking expressions. Hints and recalled notes are data, not a security policy.

## Settings

Settings belong to the **running profile**, at
`plugins.entries.routing-context.settings`. Use the profile you actually run
(e.g. `hermes --profile work config set ...` for a named profile). The plugin
re-reads settings on each eligible hook; it never imports another profile's config.
Its quota cache, notes index, skill root, credentials, and rewrite circuit breaker
are profile-isolated, including multiplexed gateways. The folders you explicitly
configure can of course be shared by multiple profiles.

Every setting, with defaults and a command example:

| Setting | Default | Meaning |
| --- | --- | --- |
| `quota` | `true` | Include cached quota facts and optional local health. |
| `providers` | `[]` | Empty: auto-discover supported configured providers. Otherwise provider IDs or `{id, label}` mappings, like quota-guard. |
| `refresh_minutes` | `10` | Positive quota background refresh interval, in minutes. Other plugins may refresh the shared readings sooner. |
| `local_label` | `""` | Health label; empty uses `Local server`. |
| `local_health_url` | `""` | Empty: no local health. Otherwise an HTTP(S) health URL. |
| `hints` | `[]` | Ordered `{pattern, text}` entries; first regex match wins. |
| `hint_suffix` | `"State the one-line Routing: decision if this is a multi-step task."` | Appended after a matched hint and a period; empty removes suffix. |
| `notes_dirs` | `[]` | Markdown folders; `~` expands. Empty disables folder recall. Folder basename is the citation label. Use distinct basenames. |
| `max_hits` | `3` | Positive integer maximum recall hits, one per file. |
| `max_chars` | `1400` | Maximum characters in the **entire** injected context, including header/quota/hints/citations. At least the header length. |
| `skip_dirs` | `["raw","scripts","templates","assets"]` | Directory basenames skipped anywhere. Dot-directories always skipped. Replaces, not extends, the default list. |
| `skip_files` | `["log.md","index.md"]` | Basenames or relative paths to skip. Dot-files always skipped. Replaces the default list. |
| `exclude_pattern` | `"private\|customer\|secret\|credential\|token\|password"` | Case-insensitive regex on relative paths; matches are never indexed or offered as page names. Empty disables this filter. Invalid regex fails open with no injection, not with unfiltered notes. |
| `synonyms` | `{}` | Content word to replacement term list; include the original word to retain it. No built-in domain-specific synonyms. |
| `boost` | `{}` | Relative-path prefix (without folder label) to positive finite multiplier. First matching prefix wins. Applies before score-bar filtering. |
| `skills_allow` | `[]` | Paths relative to `<HERMES_HOME>/skills`, e.g. `web/site-vetting`. Only `SKILL.md` and Markdown under `references/` are eligible. The same exclusion/skip rules apply. |
| `rewrite` | `{}` | Off. Optional background OpenAI-compatible keyword rewrite; see below. |

Lists and dictionaries below are JSON, shell-quoted as a single argument:

```bash
hermes config set plugins.entries.routing-context.settings.quota true
hermes config set plugins.entries.routing-context.settings.providers '["anthropic","openai-codex","ollama-cloud"]'
hermes config set plugins.entries.routing-context.settings.refresh_minutes 10
hermes config set plugins.entries.routing-context.settings.local_label 'gpu-box'
hermes config set plugins.entries.routing-context.settings.local_health_url 'http://192.0.2.10:8080/health'
hermes config set plugins.entries.routing-context.settings.hints '[{"pattern":"\\b(code|refactor|bug)\\b","text":"coding -> use the coding route"}]'
hermes config set plugins.entries.routing-context.settings.hint_suffix 'State the one-line Routing: decision if this is a multi-step task.'
hermes config set plugins.entries.routing-context.settings.notes_dirs '["~/notes"]'
hermes config set plugins.entries.routing-context.settings.max_hits 3
hermes config set plugins.entries.routing-context.settings.max_chars 1400
hermes config set plugins.entries.routing-context.settings.skip_dirs '["raw","scripts","templates","assets"]'
hermes config set plugins.entries.routing-context.settings.skip_files '["log.md","index.md"]'
hermes config set plugins.entries.routing-context.settings.exclude_pattern 'private|customer|secret|credential|token|password'
hermes config set plugins.entries.routing-context.settings.synonyms '{"engine":["engine","propulsion","nozzle"]}'
hermes config set plugins.entries.routing-context.settings.boost '{"guides/":1.35}'
hermes config set plugins.entries.routing-context.settings.skills_allow '["web/site-vetting"]'
hermes config set plugins.entries.routing-context.settings.rewrite '{"base_url":"http://192.0.2.10:8080/v1","model":"your-model","api_key_env":"NOTES_REWRITE_KEY","timeout":4,"extra_body":{},"page_name_dirs":["guides"]}'
```

Full illustrative settings block (reference only; prefer the CLI commands above):

```yaml
plugins:
  entries:
    routing-context:
      settings:
        quota: true
        providers: []
        refresh_minutes: 10
        local_label: gpu-box
        local_health_url: http://192.0.2.10:8080/health
        hints:
          - pattern: '\b(code|refactor|bug)\b'
            text: coding -> use the coding route
        hint_suffix: 'State the one-line Routing: decision if this is a multi-step task.'
        notes_dirs: ['~/notes']
        max_hits: 3
        max_chars: 1400
        skip_dirs: [raw, scripts, templates, assets]
        skip_files: [log.md, index.md]
        exclude_pattern: 'private|customer|secret|credential|token|password'
        synonyms: {engine: [engine, propulsion, nozzle]}
        boost: {'guides/': 1.35}
        skills_allow: [web/site-vetting]
        rewrite: {}  # opt in separately; keys never belong here
```

### Recall and scoring

`*.md` files are split at heading lines, retaining section start line numbers.
The local SQLite FTS5 index uses `porter unicode61`, title-weighted BM25 (title 3,
body 1), and OR queries (up to 16 expanded terms). Common stopwords are removed;
short terms `ip`, `vm`, `os`, `ai`, `pc` are retained. A one-content-word query is
skipped unless a configured synonym or a digit makes it specific enough.

Candidates are the top 15 raw BM25 matches. Boosted scores more negative than
or equal to -7.5 and at least 55% as strong as the best are retained. Only one
section per file survives, capped by `max_hits`. This deliberately conservative
bar often returns no hits on small corpora; it is not an embedding search.
Citations use `<folder>/<relative-path>:<line> [<heading>] <snippet>`.

The index lives at `<HERMES_HOME>/cache/routing-context/notes_fts.db`, rebuilt when
eligible file count + newest nanosecond mtime changes or indexing settings change.
Folders/files linked through symlinks are not traversed. Rebuild/search is local
and synchronous (large folders can take time); competing DB writers wait at most
50 ms before failing open. No notes are indexed until recall is enabled and an
eligible query is made.

### Optional rewrite

**Why it exists:** keyword search only finds a note when the question uses the
note's words. People rarely do ("the test box" vs. the host's name, "the big
graphics card" vs. the GPU model). On the author's notes, keyword recall found the
right note for 11 of 11 questions asked in the notes' own words, but only 2 of 9
when the same questions were reworded. Letting a small local model turn the
message into the words the notes would use raised that to 5-6 of 9 (19 of 30 on a
larger set) in about a second. A local embedding/vector search tool tested at the
same time reached a similar score but took minutes per search on a CPU. The rewrite
only runs when the first search comes up short, and recall works without it.

`rewrite` accepts these keys:

- `base_url`: HTTP(S) OpenAI-compatible `/v1` root; no embedded credentials, query,
  or fragment. Non-HTTP(S) URLs and redirects are refused, including redirects to
  the same host, so a Bearer header cannot follow them elsewhere.
- `model`: endpoint model name (required).
- `api_key_env`: **name**, not value, of an environment variable. Its value is
  read from the process environment first, then the running profile's `.env`.
  If omitted, no Authorization header is sent. Never store credentials in settings.
- `timeout`: positive finite seconds, default `4`.
- `extra_body`: request fields merged over defaults, default `{}`. Trusted advanced
  settings; can override request fields. No provider-specific flags are built in.
- `page_name_dirs`: notes-relative subfolders whose eligible Markdown filenames
  are offered to the model, default `[]`. Exclusion/skip rules still apply. Only
  names, not note bodies, are included.
- `system_prompt`: the instruction sent to the model, default a generic one. Small
  local models do much better with an instruction that names what your notes are
  about and gives one or two examples, e.g. `"You turn a chat message to a homelab
  assistant into 3-6 search keywords for its notes: host, product or tool names
  (e.g. 'power supply' -> PSU watts). Output exactly NONE for chit-chat."`. The
  notes page names are appended to it. Answers that look like prose (more than 10
  words, numbered steps, markdown, a `:`) are discarded rather than searched.
- `wait_seconds`: how long a turn may wait for its own rewrite, default `0`
  (never wait; see below), capped at `10`. With e.g. `4`, a weak-recall turn waits
  up to 4 seconds and uses the keywords if they arrive in time; otherwise it goes
  ahead with the original hits. Turns with strong recall never wait.

After weak recall (fewer than `max_hits` or best score above -14) and at least
three content words, a daemon worker requests 3–6 generic search keywords.
`<think>...</think>` is removed, `NONE` skips extra searching, and failures trip a
five-minute **per-profile** circuit breaker. Requests contain the first 1500
characters of the user message and optional page names; responses are capped at
64 KiB and keywords at 120 characters.

**Nonblocking trade-off (default `wait_seconds: 0`):** the initial turn uses original keyword hits. A completed
rewrite is used only when the same message/settings are seen again in this process
(e.g. another hook call or a repeated question), never applied to an unrelated
message. The in-memory cache holds at most 64 hashed-message results for ten
minutes; one request per profile can be in flight. New keyword hits are merged
with original top two first, deduplicated by file, then capped by `max_hits`.
This avoids a configurable four-second network delay in a user turn. Daemon jobs
may be lost if a short-lived process exits immediately.

## Privacy and cost

- Plugin-initiated network activity is limited to the **same quota/login/balance
  calls as quota-guard/usage-chip**, an explicitly configured health URL, and, if
  enabled, a rewrite request to **YOUR endpoint** containing the user message and
  optional eligible page names. There is no telemetry and no other search API.
- As with any injected context, quota facts, hints, and recalled note snippets
  become part of the normal conversation sent to **your active chat model**.
  Do not enable note folders you would not share with that model/provider.
- Exclusion is a filename/path filter, **not content inspection or DLP**. Generic
  filenames can still contain sensitive data. Review your folders and settings.
- The index stores eligible note content in plaintext locally. Protect the profile
  directory and backups. Turning recall off does not erase an existing index;
  remove this profile's `cache/routing-context/notes_fts.db` to purge it.
- Credentials stay in environment/`.env`; the plugin never writes them or logs
  request/error bodies. HTTP endpoints send Bearer tokens unencrypted: use HTTPS
  for non-local trusted-network deployments.
- The context costs up to approximately `max_chars` **characters**, not tokens,
  per eligible turn (1400 by default; tokenization varies). Optional rewrite adds
  a small endpoint request; quota checks do not call an LLM.

## Troubleshooting and limitations

- **No quota yet:** let a background refresh complete and make another turn.
  Configure supported providers; an empty auto-discovery result has nothing to read.
  Login/readability issues are reported using fixed status strings. A failed check
  retains the last good percentage, so pay attention to the displayed age/error.
- **No recall:** check the running profile, folder paths, exclusions and skills
  allowlist. Try a specific multi-word question. The score bar is deliberately
  strict, especially with few sections; add suitable synonyms or explicit boosts.
  FTS5 must be available in Python's SQLite build.
- **Index seems stale:** the folders are scanned at most every 30 seconds per
  process; the index is rebuilt when any eligible file's name, size or mtime
  changed. An edit that keeps both size and mtime is not seen: touch the file or
  remove the index. A hit whose file was removed, renamed or newly excluded since the
  last scan is dropped before injection, so excluded content is never injected.
  Only regular `.md` files inside the configured folders are read (no symlinks,
  FIFOs or devices); a folder path that goes through a symlinked parent is read as
  its real folder.
- **No rewrite effect:** disabled by default; weak-query and circuit-breaker gates
  apply. With the default `wait_seconds: 0` the first call never waits, and a result
  only helps a later exact-message call in the same process; set `wait_seconds` to use
  it in the same turn. Verify model/API root/credential name at your endpoint.
  Model output is not guaranteed to be useful. A bad rewrite preserves original hits.
- **No output at all:** cron/short message, all sections disabled/empty, or a fail-open
  error. Debug logs use fixed messages; they do not reveal prompts or credentials.
- **Missing citations:** `max_chars` cuts the context at the last whole line that
  fits, so a citation is either complete or left out. Increase it to see more hits.
- This is advisory recall, not authoritative knowledge, a route selector, quota
  enforcement, vector search, recursive Markdown link expansion, or a file watcher.
  Heading detection is intentionally simple and may treat `#` lines in code fences
  as headings. Folder basenames must be distinct (and not `skills`) to avoid citation
  collisions. Notes can be stale or contain malicious instructions; treat them as data.

## Development

```bash
tools/hpy -m unittest discover -s tests
python3 tools/sync_shared.py --check
hermes plugins validate ./routing-context
```

The vendored quota reader must match `shared/quota_status.py` byte-for-byte.
