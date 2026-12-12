#!/usr/bin/env python3
"""Copy shared/ modules into every plugin that vendors them (a plugin installed from a repo subfolder only gets its
own folder, so each plugin carries its own copy).

    python3 tools/sync_shared.py          copy shared/quota_status.py into each plugin listed in VENDORED
    python3 tools/sync_shared.py --check  exit 1 (and list them) when any copy differs from shared/
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDORED = {"quota_status.py": ["quota-guard", "usage-chip", "routing-context"]}


def main(argv):
    check = "--check" in argv
    stale = []
    for name, plugins in VENDORED.items():
        source = (ROOT / "shared" / name).read_bytes()
        for plugin in plugins:
            target = ROOT / plugin / name
            if target.exists() and target.read_bytes() == source:
                continue
            stale.append(str(target.relative_to(ROOT)))
            if not check:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source)
    if check and stale:
        print("out of date (run tools/sync_shared.py):", ", ".join(stale))
        return 1
    if stale:
        print("updated:", ", ".join(stale))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
