#!/usr/bin/env python3
"""Shim for ~/daemons daemon@.service: launches tracker.py daemon mode.

The upstream repo is stdlib-only and its entrypoint is tracker.py
(init|run|daemon|status), while daemon@.service expects
venv/bin/python main.py in the WorkingDirectory. Default args mirror
divar-tracker.service / README: cat=light (cars), city=1 (Tehran),
6 pages, enrich/recheck 50, recheck-hours 12, interval 300s.

Pages=6 (not 2): measured on Pi 2026-12-14, top-48 turned over ~44/48
per 6min cycle with only ~4 resighted, while exits remained in top-144.
6 pages: fetched=144, resighted=117 old tokens, errors=0.
Pass explicit args to override, e.g. main.py daemon --interval 60 ...
"""
import sys
import tracker

if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.argv += ["daemon", "--interval", "300", "--pages", "6",
                     "--enrich", "50", "--recheck", "50",
                     "--recheck-hours", "12", "--cat", "light", "--city", "1"]
    tracker.main()
