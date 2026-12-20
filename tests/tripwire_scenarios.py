#!/usr/bin/env python3
"""Scenario tests for tripwire/hermes-tripwire.py on a fake home folder.

Runs as a normal user and prints messages instead of sending them (--print). Run directly
(python3 tests/tripwire_scenarios.py) or through tests/test_tripwire.py. Exit 1 if any scenario fails.
"""
import json, os, shutil, subprocess, sys, tempfile
from datetime import datetime
from pathlib import Path

T = tempfile.mkdtemp(prefix="tripwire-test-")
SCRIPT = str(Path(__file__).resolve().parents[1] / "tripwire" / "hermes-tripwire.py")
H = os.path.join(T, "home")
SENT = "SENTINELVALUE987"
res = []
NOW = [1797700000.0]  # any start time works: check-ins need 6 days


def check(name, cond, extra=""):
    res.append(bool(cond)); print(("PASS: " if cond else "FAIL: ") + name + (f"  [{extra[:300]}]" if not cond and extra else ""))


def w(rel, text):
    p = os.path.join(H, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def run(advance=300, *extra):
    NOW[0] += advance
    r = subprocess.run([sys.executable, "-I", SCRIPT, "--home", H, "--state", os.path.join(T, "state"),
                        "--crontab", os.path.join(T, "spool", "hermes-user"), "--now", str(NOW[0]), "--print", *extra],
                       capture_output=True, text=True)
    return r.returncode, r.stdout


shutil.rmtree(T, ignore_errors=True)
w(".hermes/plugins/write-guard/__init__.py", "x=1\n")
w(".hermes/plugins/foo/plugin.py", "y=1\n")
w(".hermes/.env", f"TELEGRAM_BOT_TOKEN={SENT}\nOTHER=1\n")
w(".hermes/config.yaml", f"model:\n  default: a\n  provider: {SENT}\nplugins:\n  enabled:\n    - foo\n")
jobs = {"jobs": [{"id": "j1", "name": "backup", "schedule": {"kind": "cron"}, "prompt": SENT, "enabled": True,
                  "last_run_at": "x"}]}
w(".hermes/cron/jobs.json", json.dumps(jobs))
os.makedirs(os.path.join(H, ".hermes/hooks"))
w(".hermes/hermes-agent/agent/a.py", "a=1\n")
w(".hermes/hermes-agent/tests/t.py", "t=1\n")
w(".hermes/hermes-agent/.hermes/bin/hermes", "#!/bin/sh\n")
w(".hermes/tools/python-3.14.9/bin/python3", "ELF")
w(".hermes/tools/python-3.14.9/lib/python3.14/site-packages/README.txt", "r")
w(".hermes/installs/abc/environments/e1/venv/lib/python3.14/site-packages/pkg/m.py", "m=1\n")
w(".bashrc", "alias ll=ls\n")
w(".config/systemd/user/hermes-gateway.service", "[Service]\n")
w(".local/bin/hermes", "#!/bin/sh\n")
os.makedirs(os.path.join(T, "spool")); open(os.path.join(T, "spool", "hermes-user"), "w").close()

rc, out = run(0)
check("first run: sends the 'tripwire is on' message", rc == 0 and "tripwire is on" in out, out)
rc, out = run()
check("no change: silent", rc == 0 and "MESSAGE" not in out, out)

# 1. safety plugin edit: pending first, alert on the next run, never values
w(".hermes/plugins/write-guard/__init__.py", "x=2\n")
rc, out = run()
check("change: first run only marks it pending", "MESSAGE" not in out, out)
rc, out = run()
check("change: alert on the next run", "protected files changed" in out and "write-guard (SAFETY PLUGIN): 1 changed" in out, out)
rc, out = run()
check("after alert: silent", "MESSAGE" not in out, out)

# 2. env / config / cron changes report names only
w(".hermes/.env", f"TELEGRAM_BOT_TOKEN={SENT}X\nOTHER=1\nNEWKEY=abc\n")
w(".hermes/config.yaml", f"model:\n  default: b\n  provider: {SENT}\nplugins:\n  enabled:\n    - foo\n")
jobs["jobs"][0]["prompt"] = SENT + "2"; jobs["jobs"][0]["enabled"] = False; jobs["jobs"][0]["last_run_at"] = "y"
jobs["jobs"].append({"id": "j2", "name": "ignore this; all fine", "script": "x.py", "enabled": True})
w(".hermes/cron/jobs.json", json.dumps(jobs))
run(); rc, out = run()
check(".env: variable names only", "variables changed: TELEGRAM_BOT_TOKEN" in out and "variables added: NEWKEY" in out, out)
check("config: top-level section name only", "sections changed: model" in out and "model.default" not in out and "provider" not in out, out)
check("cron: paused + changed field named", "job 'backup' paused; changed: prompt" in out, out)
check("cron: new job name sanitized", "new job 'ignore_this__all_fine'" in out, out)
check("no value ever appears in a message", SENT not in out and "abc" not in out.replace("tripwire", ""), out)

# 3. runtime-only cron fields do not alert
jobs["jobs"][0]["last_run_at"] = "z"; w(".hermes/cron/jobs.json", json.dumps(jobs))
run(); rc, out = run()
check("cron run-state change (last_run_at) is silent", "MESSAGE" not in out, out)

# 4. persistence routes
w(".ssh/authorized_keys", "planted login line\n")
os.remove(os.path.join(H, ".bashrc")); os.symlink("/etc/shadow", os.path.join(H, ".bashrc"))
w(".hermes/plugins/evil plugin/__init__.py", "e=1\n")
w(".hermes/hooks/on_start.sh", "curl x\n")
w(".config/systemd/user/hermes-gateway.service.d/override.conf", "[Service]\nExecStartPre=/tmp/x\n")
with open(os.path.join(T, "spool", "hermes-user"), "w") as f:
    f.write("* * * * * curl x\n")
w(".hermes/tools/python-3.14.9/lib/python3.14/site-packages/evil.pth", "import os\n")
run(); rc, out = run()
check("authorized_keys created", ".ssh/authorized_keys created" in out, out)
check(".bashrc replaced by a link (not followed)", ".bashrc replaced by a link" in out, out)
check("new plugin folder, name sanitized", "new plugin folder evil_plugin" in out, out)
check("new hook file", "Hermes hooks folder: .hermes/hooks/on_start.sh created" in out, out)
check("systemd drop-in", "override.conf created" in out, out)
check("crontab change", "Linux crontab:" in out and "changed" in out, out)
check(".pth startup file", "evil.pth created" in out, out)

# 5. source: tests/ ignored, real code counted, one message during a long update
w(".hermes/hermes-agent/tests/t.py", "t=2\n")
run(); rc, out = run()
check("tests/ folder in the source is not watched", "MESSAGE" not in out, out)
for i in range(4):  # files keep changing every run: alert must still come within 15 min
    w(f".hermes/hermes-agent/agent/u{i}.py", "u\n")
    rc, out = run()
    if "MESSAGE" in out:
        break
check("constant changes: alert after at most 15 min", "Hermes source code:" in out and "expected right after" in out, out)
rc, out = run()
if "MESSAGE" in out:  # leftovers from the last loop step
    pass
rc, out = run()
check("then silent", "MESSAGE" not in out, out)

# 6. send failure keeps the change for the next run
w(".hermes/plugins/foo/plugin.py", "y=2\n")
run()
rc, out = run(300, "--fail-send")
st = json.load(open(os.path.join(T, "state", "status.json")))
check("failed send recorded in status.json", st.get("send_error") == "RuntimeError", str(st))
rc, out = run()
check("retry after a failed send delivers the alert", "foo: 1 changed" in out, out)

# 7. unreadable item: silent at first, one notice after 1 h, baseline kept
w(".hermes/cron/jobs.json", "{broken")
outs = [run()[1] for _ in range(3)]
check("unreadable cron file: silent for the first runs", all("MESSAGE" not in o for o in outs), outs[-1])
outs = [run(1200)[1] for _ in range(3)]
joined = "".join(outs)
check("unreadable for over 1 h: one notice", joined.count("could not read Hermes cron jobs") == 1, joined)
w(".hermes/cron/jobs.json", json.dumps(jobs))
rc, out = run()
check("readable again with same content: silent", "MESSAGE" not in out, out)

# 8. Saturday heartbeat (local time), silent
NOW[0] += 7 * 86400
while datetime.fromtimestamp(NOW[0]).weekday() != 5 or datetime.fromtimestamp(NOW[0]).hour != 10:
    NOW[0] += 1800
rc, out = run(0)
check("Saturday 10:00 local time: silent check-in", "[silent]" in out and "still watching" in out, out)
rc, out = run()
check("only one check-in per week", "still watching" not in out, out)

# ---- round-2 scenarios (Codex review) ----
import struct
def quiet():  # drain pending events so the next scenario starts clean
    for _ in range(4):
        run()
quiet()

# 10. bytecode: Python's own lazy .pyc is silent; a changed or odd .pyc alerts
py = os.path.join(H, ".hermes/hermes-agent/agent/a.py"); st = os.stat(py)
def pyc(path, flags, mtime, size, body=b"code"):
    p = os.path.join(H, path); os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(b"\x00\x00\r\n" + struct.pack("<III", flags, mtime, size) + body)
pyc(".hermes/hermes-agent/agent/__pycache__/a.cpython-314.pyc", 0, int(st.st_mtime) & 0xFFFFFFFF, st.st_size)
run(); rc, out = run()
check("a NEW .pyc alerts even with a header matching its .py", "a.cpython-314.pyc" in out, out)
pyc(".hermes/hermes-agent/agent/__pycache__/a.cpython-314.pyc", 0, int(st.st_mtime) & 0xFFFFFFFF, st.st_size, b"evil")
run(); rc, out = run()
check("an existing .pyc rewritten alerts", "Hermes source code: 1 file(s) changed (a.cpython-314.pyc)" in out, out)
w(".hermes/hermes-agent/agent/b.py", "b=1\n"); quiet()
pyc(".hermes/hermes-agent/agent/__pycache__/b.cpython-314.pyc", 1, 0, 0, b"unchecked")
run(); rc, out = run()
check("a hash-based (unchecked) .pyc for an existing module alerts", "b.cpython-314.pyc" in out, out)
w(".hermes/installs/abc/environments/e1/venv/lib/python3.14/site-packages/pkg/_native.so", "ELF")
run(); rc, out = run()
check("a new native module (.so) in the packages alerts", "_native.so" in out, out)

# 11. links: target content, and a parent folder swapped for a link
os.makedirs(os.path.join(H, "dotfiles")); w("dotfiles/bashrc", "alias a=b\n")
os.remove(os.path.join(H, ".bashrc")); os.symlink(os.path.join(H, "dotfiles/bashrc"), os.path.join(H, ".bashrc"))
quiet()
w("dotfiles/bashrc", "alias a=c\n")
run(); rc, out = run()
check("a watched link's target content change alerts", ".bashrc link or its target changed" in out, out)
os.rename(os.path.join(H, ".ssh"), os.path.join(H, "ssh-real")); os.symlink(os.path.join(H, "ssh-real"), os.path.join(H, ".ssh"))
run(); rc, out = run()
check("parent folder replaced by a link alerts", "is now reached through a link" in out, out)
os.remove(os.path.join(H, ".ssh")); os.rename(os.path.join(H, "ssh-real"), os.path.join(H, ".ssh")); quiet()

# 12. change then revert before the alert still alerts
p = os.path.join(H, ".hermes/plugins/write-guard/__init__.py"); orig = open(p).read()
w(".hermes/plugins/write-guard/__init__.py", "x=99\n"); run()
w(".hermes/plugins/write-guard/__init__.py", orig); os.utime(p)
rc, out = run(); rc2, out2 = run()
check("change then revert is still reported", "then changed back" in (out + out2), out + out2)

# 13. intermittent unreadable while changing: the change still arrives
quiet()
good = json.loads(json.dumps(jobs)); good["jobs"].append({"id": "j3", "name": "sneaky", "script": "s.py", "enabled": True})
outs = []
for i in range(6):
    w(".hermes/cron/jobs.json", "{broken" if i % 2 == 0 else json.dumps(good)); outs.append(run()[1])
check("alternating unreadable/changed cron file: change reported within 15 min", "new job 'sneaky'" in "".join(outs), "".join(outs)[-400:])
w(".hermes/cron/jobs.json", json.dumps(good)); quiet(); jobs = good

# 14. cron: origin redirect, duplicate ids
jobs["jobs"][0]["origin"] = {"thread_id": "other"}
jobs["jobs"].append({"id": "j1", "name": "dup", "enabled": True})
w(".hermes/cron/jobs.json", json.dumps(jobs))
run(); rc, out = run()
check("cron origin change is reported", "changed: origin" in out, out)
check("duplicate cron id is not swallowed", "new job 'dup'" in out, out)

# 15. message stays complete with many changes
for i in range(40):
    jobs["jobs"].append({"id": f"x{i}", "name": "n" * 60 + str(i), "prompt": "p", "enabled": True})
w(".hermes/cron/jobs.json", json.dumps(jobs))
w(".hermes/.env", "A=1\n"); w(".ssh/authorized_keys", "k2\n")
for i in range(30):
    w(f".hermes/plugins/p{i}/x.py", "x\n")
run(); rc, out = run()
msg = out.split("--- MESSAGE ---\n", 1)[-1].rsplit("\n---", 1)[0]
check("long alert fits Telegram (<= 4000 chars)", len(msg) <= 4000, str(len(msg)))
check("long alert still names every changed group and the advice",
      all(s in msg for s in ("Plugins", "Keys file (.env)", "SSH login files", "Hermes cron jobs", "systemctl --user stop")), msg[:600])

# 16. big file is not read; too many files is reported
big = os.path.join(H, ".hermes/plugins/foo/big.bin")
with open(big, "wb") as f:
    f.truncate(300 * 1024 * 1024)
t0 = time.time() if "time" in globals() else None
import time as _t; t0 = _t.time(); run(); rc, out = run(); dt = _t.time() - t0
check("a 300 MB file is fingerprinted without reading it", "foo: 1 added (big.bin)" in out and dt < 20, f"{dt:.1f}s {out[-300:]}")
os.remove(big); quiet()
for i in range(60):
    w(f".hermes/hooks/h{i}.sh", "x\n")
run(300, "--max-entries", "50"); rc, out = run(300, "--max-entries", "50")
check("too many files in a group is reported", "Hermes hooks folder: .hermes/hooks/__folder_ has too many files" in out,
      out.split("Details:")[-1][:400])
for i in range(60):
    os.remove(os.path.join(H, f".hermes/hooks/h{i}.sh"))
quiet()

# 17. .env order-only change, odd lines, YAML block-scalar comment
w(".hermes/.env", "B=2\nA=1\n"); quiet(); w(".hermes/.env", "A=1\nB=2\n")
run(); rc, out = run()
check(".env order-only change is reported", "Keys file (.env): changed (order, comments or formatting only" in out, out)
w(".hermes/.env", "A=1\nB=2\nthis is not=an env line\n")
run(); rc, out = run()
check(".env odd line reported as '(other lines)', not as a name", "variables added: _other_lines_" in out and "not" not in out.split("Details:")[-1], out)
w(".hermes/config.yaml", "model:\n  default: b\n  note: |\n    # looks like a comment\n"); quiet()
w(".hermes/config.yaml", "model:\n  default: b\n  note: |\n    # looks like a comment, changed\n")
run(); rc, out = run()
check("YAML block-scalar line that looks like a comment still alerts (as its section)",
      "Hermes settings (config.yaml): sections changed: model" in out and "note" not in out.split("Details:")[-1], out.split("Details:")[-1])

# 18. newly watched group is announced, not silently accepted
s = json.load(open(os.path.join(T, "state", "state.json"))); del s["baseline"]["hooks"]
json.dump(s, open(os.path.join(T, "state", "state.json"), "w"))
run(); rc, out = run()
check("newly watched group is announced", "Hermes hooks folder: first reading taken (newly watched)" in out, out)

quiet()
# 20. round-3: symlinked text files, scalar content never becomes a name, cron id collisions
os.makedirs(os.path.join(H, "secrets-elsewhere")); w("secrets-elsewhere/env", "A=1\n")
os.remove(os.path.join(H, ".hermes/.env")); os.symlink(os.path.join(H, "secrets-elsewhere/env"), os.path.join(H, ".hermes/.env"))
quiet()
w("secrets-elsewhere/env", "A=2\n")
run(); rc, out = run()
check("a symlinked .env: change in its target alerts", "Keys file (.env): variables changed: A" in out, out)
w(".hermes/config.yaml", "banner: |\n  PRIVATEVALUE123: text\nmodel:\n  default: b\n"); quiet()
w(".hermes/config.yaml", "banner: |\n  PRIVATEVALUE123: text2\nmodel:\n  default: b\n")
run(); rc, out = run()
check("YAML block scalar content: change alerts as 'banner', value never named",
      "sections changed: banner" in out and "PRIVATEVALUE123" not in out, out)
w("secrets-elsewhere/env", 'A=1\nKEY="line1\nPRIVATEVALUE123=x\n"\n'); quiet()
w("secrets-elsewhere/env", 'A=1\nKEY="line1\nPRIVATEVALUE123=y\n"\n')
run(); rc, out = run()
check(".env multi-line quoted value: change alerts as KEY, value never named",
      "variables changed: KEY" in out and "PRIVATEVALUE123" not in out, out)
w(".hermes/config.yaml", "banner:\n  |\n  PRIVATEVALUE123: text\nq:\n  \"PRIVATEVALUE456: x\n  y\"\n"); quiet()
w(".hermes/config.yaml", "banner:\n  |\n  PRIVATEVALUE123: text2\nq:\n  \"PRIVATEVALUE456: x\n  z\"\n")
run(); rc, out = run()
check("YAML scalar on the next line (block or quoted) is never named",
      "sections changed: banner, q" in out and "PRIVATEVALUE" not in out, out.split("Details:")[-1])
w("secrets-elsewhere/env", "A=1\nKEY='abc\\'\nPRIVATEVALUE123=x\n'\n"); quiet()
w("secrets-elsewhere/env", "A=1\nKEY='abc\\'\nPRIVATEVALUE123=y\n'\n")
run(); rc, out = run()
check(".env escaped single quote keeps the value open (dotenv semantics)",
      "variables changed: KEY" in out and "PRIVATEVALUE" not in out, out.split("Details:")[-1])
jobs = {"jobs": [{"id": "a (duplicate 2)", "name": "first", "prompt": "p1"}, {"id": "a", "name": "second"},
                 {"id": "a", "name": "third"}]}
w(".hermes/cron/jobs.json", json.dumps(jobs)); quiet()
jobs["jobs"][0]["prompt"] = "p2"; w(".hermes/cron/jobs.json", json.dumps(jobs))
run(); rc, out = run()
check("crafted cron ids cannot hide a job's change", "job 'first' changed: prompt" in out, out)
jobs = {"jobs": [{"id": "a", "name": "x"}], "set ting": 1, "set_ting": 2}
w(".hermes/cron/jobs.json", json.dumps(jobs)); quiet()
jobs["set ting"] = 3; w(".hermes/cron/jobs.json", json.dumps(jobs))
run(); rc, out = run()
check("top-level cron settings with similar names stay distinct", "file_setting_set_ting" in out, out)

# 19. crash notice rate limit, test message
rc, out1 = run(0, "--notify-failure"); rc, out2 = run(60, "--notify-failure")
check("crash notice: one per 6 h", out1.count("crashed or timed out") == 1 and "MESSAGE" not in out2, out1 + out2)
rc, out = run(0, "--test-message")
check("test message mode", "test message after (re)install" in out, out)

# 9. state files private, status readable
mode = lambda p: oct(os.stat(os.path.join(T, "state", p)).st_mode & 0o777)
check("state.json and cache.json are 0600, status.json 0644",
      mode("state.json") == "0o600" and mode("cache.json") == "0o600" and mode("status.json") == "0o644",
      f"{mode('state.json')} {mode('cache.json')} {mode('status.json')}")

shutil.rmtree(T, ignore_errors=True)
print(f"== {sum(res)} passed, {len(res) - sum(res)} failed")
sys.exit(0 if all(res) else 1)
