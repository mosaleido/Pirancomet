# -*- coding: utf-8 -*-
"""Small round. Only two steps. Call it from a scheduler (cron or Task Scheduler) about once an hour.

  1. Index refresh: talk_index --refresh (adds what is missing and reapplies labels; rebuilds everything every 24 hours)
  2. Labeling: talk_label --spawn (detached, once; the AI is called at most once per label_every_hours)

Only step 2 calls the AI. If step 1 fails, step 2 still runs (and vice versa). The exit code is 1 if any step failed.

    python round.py          # run once
    python round.py --dry    # only print what would be done
"""
import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import paths

STEPS = [
    ("1 index refresh", ["talk_index.py", "--refresh"]),
    ("2 labeling", ["talk_label.py", "--spawn"]),
]
STALE = 3 * 3600


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry", action="store_true", help="only print what would be done")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    lock = os.path.join(paths.home(), "round.lock")
    os.makedirs(paths.home(), exist_ok=True)
    if not a.dry:
        try:
            if time.time() - os.path.getmtime(lock) > STALE:
                os.remove(lock)
        except OSError:
            pass
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            print("The previous round is still running. Skipping this one")
            return 0
    bad = 0
    try:
        for name, argv in STEPS:
            cmd = [sys.executable, os.path.join(HERE, argv[0])] + argv[1:]
            if a.dry:
                print("[dry] %s: %s" % (name, " ".join(argv)))
                continue
            t0 = time.time()
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=HERE)
            print("[%s] exit code %d (%.1f s)" % (name, p.returncode, time.time() - t0))
            out = (p.stdout or "").strip()
            if out:
                print("    " + out.replace("\n", "\n    "))
            if p.returncode != 0:
                bad = 1
                print("    " + (p.stderr or "").strip()[-300:].replace("\n", "\n    "))
    finally:
        if not a.dry:
            try:
                os.remove(lock)
            except OSError:
                pass
    return bad


if __name__ == "__main__":
    sys.exit(main())
