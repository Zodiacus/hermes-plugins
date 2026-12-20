# tripwire

An optional, **root-owned file-change alarm** for a Hermes Agent install. Every 5 minutes a systemd timer checks the
files that a hijacked agent would want to change: its settings, keys file, plugins (including `write-guard`), cron
jobs, startup files, SSH login files, services and the Hermes code itself. When something changes, it sends you **one
Telegram message from a separate bot**. The message gives names and counts, never values.

It does not prevent anything. It makes a change visible, even when the agent made it, because the agent cannot edit,
stop or silence it.

This is **not a Hermes plugin**. It is a small standalone Python script (standard library only) with three systemd
units, installed once with `sudo`. Linux with systemd only.

- [Why it exists](#why-it-exists)
- [When it helps, and when it does not](#when-it-helps-and-when-it-does-not)
- [What it watches](#what-it-watches)
- [What the messages look like](#what-the-messages-look-like)
- [Requirements](#requirements)
- [Install](#install)
- [Everyday use: which alerts to expect](#everyday-use-which-alerts-to-expect)
- [When an alert surprises you](#when-an-alert-surprises-you)
- [Checking that the tripwire itself works](#checking-that-the-tripwire-itself-works)
- [Update, reinstall and remove](#update-reinstall-and-remove)
- [Settings](#settings)
- [How it works](#how-it-works)
- [Privacy and security](#privacy-and-security)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Files](#files)
- [Tests](#tests)
- [How it was reviewed](#how-it-was-reviewed)

## Why it exists

[`write-guard`](../write-guard/) and similar plugin guards run inside the agent, **as the same Unix user that owns the
files they protect**. A security review of `write-guard` with the official `hermes-security` plugin (December 2026)
found about 15 distinct ways around it:
- other ways to start the Hermes CLI
- quoting tricks inside a command
- tools the guard does not see
- hardlinks
- copying or moving a parent folder
- scripts scheduled to run later

That is expected for a guardrail. It stops mistakes and well-behaved models, not a prompt-injected agent that is
trying hard.

The real fixes are expensive in everyday convenience:
- Immutable files mean a `sudo` step before every settings change.
- A sandboxed terminal backend breaks script edits, logs, the `hermes` CLI and SSH.

The tripwire is the cheap middle ground. It runs as **root**, so the agent's user cannot change it. Its alerts come
from **a bot whose token only root can read**, so the agent cannot delete or fake them.

## When it helps, and when it does not

It helps when:
- the agent's user has **no passwordless sudo** (check: `sudo -n true` must answer `a password is required`). If the
  agent can become root, nothing here holds.
- you want to know about changes to settings, keys, plugins, cron jobs and startup files that you did not make.

It does not help with:
- **reads**: the agent can still read `.env`, `auth.json` and SSH keys and send them somewhere. This tool watches
  changes only.
- **preventing** a change. It reports 5 to 15 minutes later.
- a change made and fully undone between two checks (5 minutes apart).

## What it watches

`HOME` is the home folder of the user that runs Hermes; `HERMES_HOME` defaults to `HOME/.hermes`.

| Group in the message | Paths | What the message names |
|---|---|---|
| Plugins | `HERMES_HOME/plugins/` (all files except `.git`) | each changed plugin folder and a few file names; `write-guard` and `quota-guard` are marked `SAFETY PLUGIN` |
| Keys file (.env) | `HERMES_HOME/.env` | variable names only |
| SSH login files | `HOME/.ssh/authorized_keys`, `authorized_keys2`, `config`, `rc`, `environment` | file names |
| Background services | `HOME/.config/systemd/user/`, `HOME/.config/environment.d/`, `HOME/.config/autostart/` | file names |
| Linux crontab | `/var/spool/cron/crontabs/USER` | changed / created / deleted |
| Shell and git startup files | `.bashrc`, `.profile`, `.bash_profile`, `.bash_login`, `.bash_logout`, `.pam_environment`, `.gitconfig`, `.config/git/config` | file names |
| Hermes hooks folder | `HERMES_HOME/hooks/` | file names |
| Launchers and Python startup files | `HOME/.local/bin/hermes`, the Hermes launcher, the bundled Python interpreter, its `*.pth` and `*customize.py` files | file names |
| Hermes settings (config.yaml) | `HERMES_HOME/config.yaml` | top-level section names only (for example `model`, `plugins`) |
| Hermes cron jobs | `HERMES_HOME/cron/jobs.json` | job names and changed field names; run state (last run, next run, errors, ...) is ignored |
| Hermes source code | `HERMES_HOME/hermes-agent/`: `.py`, `.pyc`, `.so` (not `tests`, `docs`, `website`, `node_modules`, `.git`, venvs) | counts and a few file names |
| Hermes Python packages | `HERMES_HOME/installs/*/environments/*/venv/lib/python3*/site-packages/`: `.py`, `.pyc`, `.so`, `.pth` | counts and a few file names |

A watched symlink is checked by its target and by the target's content, as long as the target is inside `HOME` or
`HERMES_HOME`. Compiled Python (`.pyc`) is watched because Python runs it instead of the `.py` when it looks current.

## What the messages look like

A change (values never appear; names are cleaned to letters, digits and `._/@+-`):

```text
gpu-box tripwire: protected files changed (first seen Sat 12-19 19:36 PST).
Changed: Plugins, Hermes cron jobs.

If you did this (a settings change, hermes update, plugin install, or a cron job you asked Hermes for), you can
ignore it. If not, treat Hermes as possibly compromised: run `systemctl --user stop hermes-gateway hermes-dashboard`
on gpu-box and check before asking Hermes about it.

Details:
- Plugins: write-guard (SAFETY PLUGIN): 1 changed (__init__.py)
- Hermes cron jobs: new job 'nightly-sync'
```

The `Changed:` list and the advice always come first, so a long message can only lose details. Each detail line is
capped, and the whole message fits in one Telegram message. If something changed and was then changed back before the
alert went out, the line ends with `(then changed back before this message)`.

Other messages, all rare:

| Message | When |
|---|---|
| `... tripwire is on. Every 5 minutes it checks: ...` | After the first install (proves alerts reach you). |
| `... test message after (re)install` | After a reinstall. |
| `... first reading taken (newly watched)` | A new watch group appeared, for example after updating the tripwire. |
| `... could not read X several times during the last hour` | Something stays unreadable, so changes there may go unseen. |
| `... could not be fully checked (the scan took too long)` | A run hit its time budget. |
| `... its last check crashed or timed out` | Sent by a separate root unit, at most every 6 hours. |
| `... still watching. N change alert(s) since the last check-in.` | Saturdays from 10:00, **silent** (no sound). |

## Requirements

- Linux with systemd, and `/usr/bin/python3` (3.10 or newer; tested with 3.12 and 3.14). No extra packages.
- `sudo` for the install, done by you. The agent's user must not have passwordless sudo.
- A Telegram account, and a new bot from @BotFather (recommended; see step 1).
- Hermes Agent installed as a normal user, with the standard `HERMES_HOME` layout.

## Install

1. **Make a bot for the alerts.** In Telegram, open @BotFather, send `/newbot`, pick any name, and copy the token. Open
   your new bot and press **Start**; a bot can only message you after that. Using a bot of its own matters: with
   Hermes' bot token, the agent could delete the alerts after they arrive.

2. **Use a copy of this folder that the agent cannot edit.** The files are only protected once the installer has copied
   them into root-owned locations. For example:

   ```sh
   sudo git clone https://github.com/Zodiacus/hermes-plugins.git /root/hermes-plugins
   sudo /root/hermes-plugins/tripwire/install.sh --user <user-that-runs-hermes>
   ```

   Options: `--user NAME` (default: the user that ran `sudo`), `--hermes-home DIR` (default `HOME/.hermes`).

3. **Answer two questions.**
   - Paste the bot token. It isn't shown; press Enter alone to reuse Hermes' bot instead, which is weaker.
   - Enter your numeric Telegram user id. If Hermes' `.env` has `TELEGRAM_ALLOWED_USERS`, the installer offers its
     first id.

4. **Check Telegram.** Within a minute the new bot sends `... tripwire is on`. If nothing arrives, run
   `journalctl -u hermes-tripwire -n 20`.

The installer prints the SHA-256 of the installed script and the next timer run. The first scan of a typical install
(about 35,000 files) takes around 6 seconds; later runs take about 1 second.

## Everyday use: which alerts to expect

You will get an alert, which you can ignore, after:
- **your own changes**: settings in the desktop app, `hermes config set`, a model switch, editing `.env`.
- **`hermes update`**: source code, packages and compiled files. Usually this is one message, because changes that are
  still in progress are collected for up to 15 minutes.
- **plugin installs and updates**, including automatic plugin updates by the gateway.
- **cron jobs** that you or Hermes create, edit, pause or resume.

Compiled Python files can cause a one-off alert when Python compiles a module for the first time. To avoid that,
precompile once before installing, as the Hermes user, with the Python that runs Hermes:

```sh
<hermes-python> -I -m compileall -q --invalidation-mode timestamp \
  -x '/(tests|docs|website|node_modules|\.git)/' "$HERMES_HOME/hermes-agent" "$HERMES_HOME/plugins"
```

## When an alert surprises you

1. Stop the agent first: `systemctl --user stop hermes-gateway hermes-dashboard` (and close any open Hermes sessions).
2. Look at the named files yourself, not through Hermes. `git diff` helps if you keep `HERMES_HOME` folders in git.
3. Check `HOME/.ssh/authorized_keys`, `crontab -l` and `systemctl --user list-unit-files` for anything you don't recognise.
4. Rotate keys the agent could read (`.env`, `auth.json`, SSH keys) if you think it was compromised.

## Checking that the tripwire itself works

- **Saturday check-in:** a silent message every Saturday from 10:00 local time.
- **Crash notice:** a crash, timeout or out-of-memory kill triggers `hermes-tripwire-failed.service`, which sends one
  notice at most every 6 hours.
- **Status file:** `/var/lib/hermes-tripwire/status.json` is readable by everyone, so your own health check can read it:

  | Field | Meaning |
  |---|---|
  | `last_run` | Unix time of the last run |
  | `last_ok_send` | Unix time of the last delivered message |
  | `send_error` | Error type of the last failed send in this run, or `null` |
  | `pending_since` | A change is waiting to be sent since then, or `null` |
  | `scan_failed` | Group names that could not be read in this run |
  | `alerts_total` | Change alerts sent so far |

  Example check for a health script:

  ```python
  st = json.load(open("/var/lib/hermes-tripwire/status.json"))
  if time.time() - st["last_run"] > 20 * 60:
      problems.append("tripwire has not run for 20 minutes")
  if st.get("send_error") and time.time() - (st.get("last_ok_send") or 0) > 3600:
      problems.append("tripwire cannot send its Telegram alerts")
  ```

- **Log:** `journalctl -u hermes-tripwire`. Exception types only, never values or URLs.

## Update, reinstall and remove

- **Update:** update your root-owned copy (`sudo git -C /root/hermes-plugins pull`), then run `install.sh` again. It
  keeps the bot settings and the baseline and sends a test message. If the new version fingerprints something
  differently, expect one alert for that group.
- **Remove:** `sudo /root/hermes-plugins/tripwire/install.sh --uninstall`. This stops and removes the units, the
  script, the alert settings and the state.

## Settings

Constants at the top of `hermes-tripwire.py`. Edit your root-owned copy, then reinstall.

| Constant | Default | Meaning |
|---|---|---|
| `SETTLE_MAX` | 15 min | Alert at the latest this long after a change was first seen. Changes that are still in progress are collected until two runs see the same state. |
| `ERROR_NOTICE_AFTER` | 1 h | Report a group that keeps failing to read for this long. |
| `ERROR_CLEAR_AFTER` | 1 h | Forget a read failure only after this long without one, so intermittent failures add up. |
| `FAIL_NOTICE_EVERY` | 6 h | Minimum gap between crash notices. |
| `HEARTBEAT_WEEKDAY`, `HEARTBEAT_HOUR` | 5, 10 | Saturday from 10:00 local time. |
| `TIME_BUDGET` | 150 s | Per run; systemd stops a run at 240 s. |
| `MAX_HASH` | 256 MB | Bigger files are fingerprinted by identity and times without being read. |
| `MAX_ENTRIES` | 100,000 | Files per group; more is reported as `too many files to check`. |
| `SOURCE_EXCLUDE`, `CODE_EXT` | see code | Folders skipped and file types watched in the Hermes source and packages. |

The watch list itself is `watch_list()`. The run interval is in `hermes-tripwire.timer` (`OnUnitActiveSec=5min`).
Times use the system time zone; to change it, add `Environment=TZ=Area/City` to `hermes-tripwire.service.in`.

## How it works

- **Every 5 minutes:** read everything in the watch list, compare it with the baseline, and turn each difference into
  an **event**. An event stays until a message about it has been **delivered**, even when the file is changed back or
  becomes unreadable. When two runs in a row see the same state, or 15 minutes have passed, all events go out in one
  message and the baseline moves forward.
- **Fingerprints:**
  - Files are hashed with SHA-256. A stat cache (device, inode, size, modification and change time) avoids re-reading
    unchanged files. A normal user cannot set the change time back.
  - Text summaries (`.env` values, `config.yaml` sections, cron fields) use an HMAC with a random per-install key, so
    the state file holds no plain hashes of short secrets.
  - For `.env` and `config.yaml`, an HMAC of the whole file decides whether anything changed. The parsed names only
    say what changed.
- **Race-safe reading:**
  - Every path is opened one folder at a time from `/` with `O_NOFOLLOW`, so a symlink planted anywhere in the path is
    noticed, not followed. Folders are walked through folder handles (`os.fwalk`).
  - Each file is hashed from one open handle, and its identity is compared before and after reading. A file that
    changes during the read is reported as `changed while being read`.
- **Never executes what it watches:** no shell, no `git`, no Hermes interpreter, no imports of watched code. Parsing
  is limited to JSON and line-based text.
- **Sandbox:** `ProtectSystem=strict`, `ProtectHome=read-only`, `CapabilityBoundingSet=CAP_DAC_READ_SEARCH` (it can
  read files but not change them), `NoNewPrivileges`, a `@system-service` syscall filter, `MemoryDenyWriteExecute`,
  IPv4/IPv6/Unix sockets only, `MemoryMax=768M`, `TasksMax=16`. The crash-notice unit has no capabilities and no
  access to home folders.

## Privacy and security

- **Messages:** fixed wording plus cleaned names and counts. They never include file contents, values, or fragments of
  multi-line values; names come only from structure that is certain (top-level YAML keys, `.env` names using
  python-dotenv quoting).
- **Telegram** receives those names and counts, sent to the one chat set at install time.
- **Bot token:**
  - Stored only in `/etc/hermes-tripwire/alert.env` (root, mode 0600).
  - It never appears on a command line; the installer uses shell built-ins.
  - HTTP redirects are refused, because the token is part of the request URL.
- **State:**
  - `state.json` and `cache.json` are root-only (0600). They hold hashes, HMACs and the HMAC key, not contents.
  - `status.json` holds times and counts only.
- **Network:** only `https://api.telegram.org`.

## Limitations

- **Detection, not prevention.** Changes are reported 5 to 15 minutes after they happen.
- **Reads are not watched.** Anything the agent's user can read, a hijacked agent can send away.
- **Polling:** a change made and fully undone between two runs is missed.
- **Not watched, because they change too often or are out of scope:**
  - `auth.json` (token refresh), Hermes' `scripts/`, `skills/` and `memories/`
  - JavaScript in `node_modules`
  - tools that update themselves (for example the Claude CLI)
  - the inside of folders reached through a symlink
  - anything outside `HOME` and `HERMES_HOME` apart from the crontab
- **Installer trust:** run it from a copy the agent cannot edit. Before that copy is made, the agent could change it.
- **Reusing Hermes' own bot** lets the agent delete alerts after they arrive. Use a separate bot.
- **Telegram outages** delay alerts but do not lose them: events stay until delivered, and `status.json` shows
  `pending_since`.
- **Tested environment:** Linux with systemd on Ubuntu 24.04, as a normal user and under the same syscall and memory
  sandbox (`systemd-run --user`). The full root install has not yet run on a real system, so check the first messages
  and `journalctl -u hermes-tripwire` after installing.

## Troubleshooting

| Symptom | What to check |
|---|---|
| No `tripwire is on` message | Press **Start** in the new bot, then `sudo systemctl start hermes-tripwire.service`. Check `journalctl -u hermes-tripwire -n 20` for the error type. |
| `HTTPError` in the log | Wrong token, or the bot was never started. Reinstall after `sudo rm /etc/hermes-tripwire/alert.env`. |
| An alert after every `hermes update` | Expected. Ignore it if you ran the update. |
| A one-off alert naming `.pyc` files | Python compiled a module for the first time. Precompile (see above) to avoid it. |
| `could not read ... during the last hour` | Look at the named group: a file replaced by something odd, a permission problem, or a parse error in `jobs.json`. |
| `too many files to check` | Over 100,000 files in one group. Find out why before raising `MAX_ENTRIES`. |
| The timer is not running | `systemctl status hermes-tripwire.timer`; re-run `install.sh`. |

## Files

| Installed path | From | Mode |
|---|---|---|
| `/usr/local/sbin/hermes-tripwire` | `hermes-tripwire.py` | root 0755 |
| `/etc/systemd/system/hermes-tripwire.service` | `hermes-tripwire.service.in` (paths filled in) | root 0644 |
| `/etc/systemd/system/hermes-tripwire.timer` | `hermes-tripwire.timer` | root 0644 |
| `/etc/systemd/system/hermes-tripwire-failed.service` | `hermes-tripwire-failed.service` | root 0644 |
| `/etc/hermes-tripwire/alert.env` | written by `install.sh` (`BOT_TOKEN`, `ALERT_TO`) | root 0600 |
| `/var/lib/hermes-tripwire/state.json`, `cache.json` | written by the script | root 0600 |
| `/var/lib/hermes-tripwire/status.json` | written by the script | 0644 |

Script options, for tests and manual use:
- `--home`, `--hermes-home`, `--state`, `--conf`, `--crontab`
- `--print` (print instead of send), `--fail-send`, `--now`, `--max-entries`
- `--test-message`, `--notify-failure`

## Tests

```sh
python3 tests/tripwire_scenarios.py                       # 56 scenarios on a fake home folder
python3 -m unittest discover -s tests -p test_tripwire.py # the same, as a unit test
```

The scenarios run the real script as a normal user with `--print`, in a temp folder.

They cover:
- **basic changes:** pending changes, settle and alert, silence after an alert, `.env`, config and cron changes
  reported as names only, cron run state ignored
- **persistence routes:** `authorized_keys`, a symlinked `.bashrc`, new plugins, hooks, systemd drop-ins, crontab,
  `.pth` files
- **bytecode and native modules:** new or changed `.pyc`, unchecked-hash `.pyc`, `.so`
- **symlinks:** a link target changing, a parent folder replaced by a link
- **change timing:** change then revert, a file that alternates between unreadable and changed
- **cron identities:** a changed delivery origin, duplicate and crafted job ids
- **failure handling:** a failed send and retry, a 1-hour read failure, the crash-notice rate limit
- **limits:** long messages, large files, too many files
- **parsing:** `.env` order, multi-line `.env` values, YAML block scalars and comments
- **other:** newly watched groups, the Saturday check-in, file modes

## How it was reviewed

An independent model (OpenAI Codex) reviewed the design and code in three rounds before release. Each round found real
gaps, and each finding got a scenario test.

| Round | Found | Fixed by |
|---|---|---|
| 1 | Bytecode and symlink targets not watched; heuristic summaries could hide changes; cron fields missing; changes could be forgotten; no limits; path races; long messages cut | Raw-file HMACs, cron runtime denylist, persistent events, limits plus crash notice, `O_NOFOLLOW` traversal and descriptor checks, capped message layout |
| 2 | A crafted `.pyc` with a matching header passed as compiled by Python itself; symlinked text files; value fragments as names; cron id collisions | Every new `.pyc` alerts; text files follow one link inside home; stricter name rules; disjoint cron identities |
| 3 | YAML scalars starting on the next line, and escaped single quotes in `.env`, could still put value fragments in names | Top-level YAML names only; python-dotenv quoting rules |

The last round's fixes only made name reporting stricter. A change is detected either way, because the whole-file
HMAC decides.
