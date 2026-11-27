#!/usr/bin/env python3
"""Progress of a run, from its log directory. Runs on the login node: `rikyu.sh status [run]`.

Usage: status.py <run-dir> [log-lines]
"""
import json
import os
import subprocess
import sys
import time

run = sys.argv[1]
nlines = int(sys.argv[2]) if len(sys.argv) > 2 else 8


def lines(name):
    try:
        with open(os.path.join(run, name)) as f:
            return f.read().splitlines()
    except OSError:
        return []


def tail(name, n):
    """Last n lines without reading the whole file."""
    try:
        return subprocess.run(["tail", "-n", str(n), os.path.join(run, name)], capture_output=True, text=True).stdout.splitlines()
    except OSError:
        return []


print(f"run: {os.path.basename(run.rstrip('/'))}")
phases = [json.loads(l) for l in lines("phases.jsonl")]
if phases:
    print(f"{'phase':<18}{'wall[s]':>10}{'cpu[s]':>10}{'avg cores':>10}{'rc':>4}")
    for p in phases:
        if "t0" not in p:
            print(f"{p['phase']:<18} interrupted")
            continue
        wall = p["t1"] - p["t0"]
        cpu = p["cpu_usec"] / 1e6
        print(f"{p['phase']:<18}{wall:>10.1f}{cpu:>10.1f}{cpu / wall if wall > 0 else 0:>10.1f}{p['rc']:>4}")

cur = (lines("phase") or ["?"])[0]
code = lines("exit_code")
if code:
    print(f"finished: exit code {code[0]}")
else:
    print(f"current phase: {cur}")
    log = tail(f"{cur}.log", nlines)
    if log:
        print(f"--- last lines of {cur}.log")
        print("\n".join(l[:200] for l in log))

samples = [json.loads(l) for l in tail("resmon.jsonl", 6) if l.startswith("{")]
meta = json.loads("".join(lines("resmon.meta.json")) or "{}")
if len(samples) >= 2 and not code:
    a, b = samples[0], samples[-1]
    dt = b["t"] - a["t"]
    busy = sum(b["cpu"]) - sum(a["cpu"]) - (b["cpu"][3] - a["cpu"][3]) - (b["cpu"][4] - a["cpu"][4])
    tick, ncpu = meta.get("tick", 100), meta.get("ncpu", 1)
    cg = b["cg"]
    names = {}
    for l in lines("procs.jsonl"):
        r = json.loads(l)
        names[r["pid"]] = r["comm"]
    count = {}
    for r in b["procs"]:
        c = names.get(r[0], "?")
        count[c] = count.get(c, 0) + 1
    age = time.time() - b["t"]
    print(f"--- resources ({age:.0f}s ago, over {dt:.0f}s): {busy / tick / dt:.1f} of {ncpu} cores busy, "
          f"memory {(cg['mem_cur'] or 0) / 2**30:.1f} GiB (peak {(cg['mem_peak'] or 0) / 2**30:.1f}), "
          f"active processes: {', '.join(f'{k}×{v}' for k, v in sorted(count.items(), key=lambda kv: -kv[1])[:6])}")
