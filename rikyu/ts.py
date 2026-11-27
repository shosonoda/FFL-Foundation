#!/usr/bin/env python3
"""Copy stdin to stdout and to a log file whose lines are prefixed with the seconds since start.

Usage: ts.py <logfile>
"""
import sys
import time

t0 = time.time()
with open(sys.argv[1], "a", buffering=1) as log:
    log.write(f"# start {t0:.3f}\n")
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", "replace")
        log.write(f"[{time.time() - t0:9.2f}] {line}")
        sys.stdout.write(line)
        sys.stdout.flush()
    log.write(f"# end {time.time():.3f}\n")
