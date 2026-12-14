#!/usr/bin/env python3
"""Shim for ~/daemons daemon@.service: launches tracker.py daemon mode.

The upstream repo is stdlib-only and its entrypoint is tracker.py
(init|run|daemon|status), while daemon@.service expects
venv/bin/python main.py in the WorkingDirectory. Default args mirror
divar-tracker.service / README: cat=light (cars), cities=1 Tehran, 2 Karaj,
762 Maragheh (one process, one DB, target-scoped phases),
6 pages, enrich 80, recheck 100, recheck-hours 72, interval 300s.

Pages=6 (not 2): measured on Pi 2026-12-14, top-48 turned over ~44/48
per 6min cycle with only ~4 resighted, while exits remained in top-144.
6 pages: fetched=144, resighted=117 old tokens, errors=0.
Recheck 100/72h (not 50/12h): at ~150 cycles/day that is ~15k rechecks/day
sustaining a ~45k active pool; 50/12h saturated at ~4.7k active.
Pass explicit args to override, e.g. main.py daemon --interval 60 ...
"""
import sys
import tracker

if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.argv += ["daemon", "--interval", "300", "--pages", "6",
                     "--enrich", "80", "--recheck", "100",
                     "--recheck-hours", "72", "--cat", "light",
                     "--city", "1", "--city", "2", "--city", "762"]
    tracker.main()
