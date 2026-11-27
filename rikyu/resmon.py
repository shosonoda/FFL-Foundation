#!/usr/bin/env python3
"""Resource sampler for a Slurm job on RIKYU.

Writes one JSON line per interval to `<run>/resmon.jsonl` and registers every process of the job
once in `<run>/procs.jsonl`. Everything is read from /proc and the job's cgroup (v2), so the numbers
are those of this job and not of the neighbours sharing the node:

- `cpu`    jiffies summed over the CPUs the job is pinned to (user, nice, system, idle, iowait, irq,
           softirq, steal), plus `cpu_node` for the whole node;
- `cg`     the job cgroup: cpu.stat, memory.current/peak, memory.stat (anon, file), io.stat, PSI;
- `procs`  [pid, cpu_ticks, rss_kb, threads, read_bytes, write_bytes, rchar, wchar] of each process
           of the job whose CPU time moved since the last sample;
- `disk`   /proc/diskstats of the device behind the scratch directory;
- `lustre` llite stats (every 5th sample), `net` /proc/net/dev totals, `gpu` nvidia-smi (every 30 s).

The current phase is read from `<run>/phase`, which the job script rewrites when it enters a phase.

Usage: resmon.py <run-dir> [interval-seconds]
"""
import glob
import json
import os
import subprocess
import sys
import time

RUN = sys.argv[1]
INTERVAL = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
TICK = os.sysconf("SC_CLK_TCK")
PAGE_KB = os.sysconf("SC_PAGE_SIZE") // 1024
SELF = os.getpid()


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def job_cgroup():
    """The cgroup directory of the whole job (`.../job_<id>`), or of this process as a fallback."""
    line = (read("/proc/self/cgroup") or "").strip().splitlines()
    rel = next((l.split("::", 1)[1] for l in line if l.startswith("0::")), "")
    parts = rel.split("/")
    for i, p in enumerate(parts):
        if p.startswith("job_"):
            return "/sys/fs/cgroup" + "/".join(parts[: i + 1])
    return "/sys/fs/cgroup" + rel


CG = job_cgroup()
CPUS = sorted(os.sched_getaffinity(0))


def cpu_sample():
    own = [0] * 8
    node = None
    wanted = {"cpu%d" % c for c in CPUS}
    for l in (read("/proc/stat") or "").splitlines():
        if not l.startswith("cpu"):
            break
        f = l.split()
        if f[0] == "cpu":
            node = [int(x) for x in f[1:9]]
        elif f[0] in wanted:
            for i in range(8):
                own[i] += int(f[1 + i])
    return own, node


def flat(text):
    """`key value` lines -> dict of ints."""
    out = {}
    for l in (text or "").splitlines():
        f = l.split()
        if len(f) == 2:
            try:
                out[f[0]] = int(f[1])
            except ValueError:
                pass
    return out


def psi(name):
    """PSI file -> {'some': total_usec, 'full': total_usec}."""
    out = {}
    for l in (read(f"{CG}/{name}.pressure") or "").splitlines():
        f = l.split()
        for kvp in f[1:]:
            k, v = kvp.split("=")
            if k == "total":
                out[f[0]] = int(v)
    return out


def cgroup_sample():
    cs = flat(read(f"{CG}/cpu.stat"))
    ms = flat(read(f"{CG}/memory.stat"))
    io = {}
    for l in (read(f"{CG}/io.stat") or "").splitlines():
        f = l.split()
        if len(f) > 1:
            io[f[0]] = {k: int(v) for k, v in (x.split("=") for x in f[1:]) if v.isdigit()}

    def num(name):
        t = (read(f"{CG}/{name}") or "").strip()
        return int(t) if t.isdigit() else None

    return {
        "cpu": {k: cs.get(k) for k in ("usage_usec", "user_usec", "system_usec", "nr_throttled", "throttled_usec")},
        "mem_cur": num("memory.current"),
        "mem_peak": num("memory.peak"),
        "mem": {k: ms.get(k) for k in ("anon", "file", "kernel", "shmem", "file_dirty", "file_writeback")},
        "pids": num("pids.current"),
        "io": io,
        "psi": {n: psi(n) for n in ("cpu", "memory", "io")},
    }


def job_pids():
    pids = set()
    for root, _dirs, files in os.walk(CG):
        if "cgroup.procs" in files:
            for p in (read(os.path.join(root, "cgroup.procs")) or "").split():
                pids.add(int(p))
    pids.discard(SELF)
    return pids


known = {}  # pid -> (starttime, last cpu ticks)
procs_file = open(os.path.join(RUN, "procs.jsonl"), "a")


def proc_sample(now):
    rows = []
    for pid in job_pids():
        st = read(f"/proc/{pid}/stat")
        if not st:
            continue
        rp = st.rfind(")")
        comm = st[st.find("(") + 1 : rp]
        f = st[rp + 2 :].split()
        ticks = int(f[11]) + int(f[12])
        threads, start, rss_kb = int(f[17]), int(f[19]), int(f[21]) * PAGE_KB
        prev = known.get(pid)
        if prev is None or prev[0] != start:
            cmd = (read(f"/proc/{pid}/cmdline") or "").replace("\0", " ").strip()
            procs_file.write(json.dumps({"t": now, "pid": pid, "start": start, "ppid": int(f[1]), "comm": comm, "cmd": cmd[:600]}) + "\n")
            prev = (start, -1)
        if ticks != prev[1]:
            io = flat((read(f"/proc/{pid}/io") or "").replace(":", ""))
            rows.append([pid, ticks, rss_kb, threads, io.get("read_bytes", 0), io.get("write_bytes", 0), io.get("rchar", 0), io.get("wchar", 0)])
        known[pid] = (start, ticks)
    procs_file.flush()
    return rows


def scratch_device():
    best = ("", None)
    target = os.environ.get("FFL_SCRATCH", "/tmp")
    for l in (read("/proc/mounts") or "").splitlines():
        dev, mnt = l.split()[:2]
        if (target == mnt or target.startswith(mnt.rstrip("/") + "/")) and len(mnt) > len(best[0]) and dev.startswith("/dev/"):
            best = (mnt, os.path.basename(dev))
    return best[1]


DEV = scratch_device()


def disk_sample():
    for l in (read("/proc/diskstats") or "").splitlines():
        f = l.split()
        if f[2] == DEV:
            # reads, sectors read, ms reading, writes, sectors written, ms writing, ms doing io
            return [int(f[3]), int(f[5]), int(f[6]), int(f[7]), int(f[9]), int(f[10]), int(f[12])]
    return None


def lustre_sample():
    out = {}
    for path in glob.glob("/proc/fs/lustre/llite/*/stats") + glob.glob("/sys/kernel/debug/lustre/llite/*/stats"):
        fs = path.split("/")[-2].rsplit("-", 1)[0]
        d = {}
        for l in (read(path) or "").splitlines():
            f = l.split()
            if len(f) >= 4 and f[2] == "samples":
                d[f[0]] = [int(f[1]), int(f[6]) if len(f) >= 7 else 0]
        if d:
            out[fs] = d
    return out


def net_sample():
    rx = tx = 0
    for l in (read("/proc/net/dev") or "").splitlines()[2:]:
        name, rest = l.split(":", 1)
        if name.strip() == "lo":
            continue
        f = rest.split()
        rx += int(f[0])
        tx += int(f[8])
    return [rx, tx]


def gpu_sample():
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,utilization.gpu,memory.used,power.draw", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout
        return [[x.strip() for x in l.split(",")] for l in out.strip().splitlines()]
    except Exception:
        return None


def meminfo():
    m = flat((read("/proc/meminfo") or "").replace(":", "").replace(" kB", ""))
    return {k: m.get(k) for k in ("MemTotal", "MemAvailable", "Cached", "Dirty", "Writeback")}


def main():
    with open(os.path.join(RUN, "resmon.meta.json"), "w") as f:
        json.dump({"cgroup": CG, "cpus": CPUS, "ncpu": len(CPUS), "tick": TICK, "interval": INTERVAL,
                   "scratch_dev": DEV, "host": os.uname().nodename, "node_cpus": os.cpu_count()}, f)
    out = open(os.path.join(RUN, "resmon.jsonl"), "a")
    n = 0
    last_gpu = 0.0
    nxt = time.time()
    while True:
        now = time.time()
        own, node = cpu_sample()
        s = {
            "t": round(now, 2),
            "phase": (read(os.path.join(RUN, "phase")) or "").strip(),
            "cpu": own,
            "cpu_node": node,
            "load": (read("/proc/loadavg") or "").split()[:3],
            "cg": cgroup_sample(),
            "procs": proc_sample(now),
            "disk": disk_sample(),
            "net": net_sample(),
            "meminfo": meminfo(),
        }
        if n % 5 == 0:
            s["lustre"] = lustre_sample()
        if now - last_gpu >= 30:
            s["gpu"] = gpu_sample()
            last_gpu = now
        out.write(json.dumps(s, separators=(",", ":")) + "\n")
        out.flush()
        n += 1
        nxt += INTERVAL
        time.sleep(max(0.05, nxt - time.time()))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
