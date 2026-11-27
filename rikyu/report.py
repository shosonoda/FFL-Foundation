#!/usr/bin/env python3
"""Turn the logs of a RIKYU run into a self-contained HTML report (in Japanese).

Usage: report.py <run-dir> [repo-root] [--public <file>]

Reads what `rikyu.sh fetch` copied (phases.jsonl, resmon.jsonl, procs.jsonl, <phase>.log, sacct.txt)
and writes <run-dir>/report.html. `<run-dir>/analysis.html`, if present, is embedded as the analysis
section: it is the one part written by hand. The repository is only read for the import graph.

With `--public`, a second copy is written to <file> for publishing: the logs name the account, the
project and the storage servers' addresses, and that copy has them replaced (see `redact`).
"""
import html
import json
import os
import re
import sys

ARGS = sys.argv[1:]
PUBLIC = None
if "--public" in ARGS:
    i = ARGS.index("--public")
    PUBLIC = os.path.abspath(ARGS[i + 1])
    del ARGS[i:i + 2]
RUN = os.path.abspath(ARGS[0])
ROOT = os.path.abspath(ARGS[1]) if len(ARGS) > 1 else os.path.dirname(os.path.dirname(os.path.dirname(RUN)))
YEN_PER_GPU_HOUR = 300


def read(name):
    try:
        with open(os.path.join(RUN, name), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def load_jsonl(name):
    out = []
    for line in read(name).splitlines():
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass  # a line cut off while the job was still writing
    return out


def log_lines(name):
    """[(seconds since the phase began, text)] of a phase log."""
    out = []
    for line in read(name + ".log").splitlines():
        m = re.match(r"\[\s*([\d.]+)\] (.*)", line)
        if m:
            out.append((float(m.group(1)), m.group(2)))
    return out


# ---------------------------------------------------------------- samples -> rates, processes

def digest(samples, regs, tick):
    """One pass over the samples: per-interval rates of the job, and one record per process."""
    regs = sorted(regs, key=lambda r: r["t"])
    ri, cur, procs, rates, prev = 0, {}, [], [], None
    for s in samples:
        while ri < len(regs) and regs[ri]["t"] <= s["t"] + 1e-6:
            r = regs[ri]
            ri += 1
            rec = {"pid": r["pid"], "comm": r["comm"], "cmd": r["cmd"], "first": r["t"], "last": r["t"], "cpu": 0.0,
                   "rss": 0, "thr": 0, "rb": 0, "rc": 0, "wc": 0, "phase": s.get("phase", "")}
            cur[r["pid"]] = rec
            procs.append(rec)
        # Rows are [pid, cpu ticks, rss kB, threads, read_bytes, write_bytes, rchar, wchar]. write_bytes
        # is not used: it counts whole dirtied pages, which on a 64 KiB-page kernel overstates the many
        # small files a Lean build writes several times over. wchar is what the processes handed to write().
        io_r = io_rc = io_wc = nlean = 0
        for row in s["procs"]:
            rec = cur.get(row[0])
            if rec is None:
                continue
            io_r += max(0, row[4] - rec["rb"])
            io_rc += max(0, row[6] - rec["rc"])
            io_wc += max(0, row[7] - rec["wc"])
            rec.update(last=s["t"], cpu=row[1] / tick, rss=max(rec["rss"], row[2]), thr=max(rec["thr"], row[3]), rb=row[4], rc=row[6], wc=row[7])
            nlean += rec["comm"] == "lean"
        if prev is not None and s["t"] > prev["t"]:
            dt = s["t"] - prev["t"]
            a, b = prev["cg"], s["cg"]

            def cpu(k):
                return ((b["cpu"].get(k) or 0) - (a["cpu"].get(k) or 0)) / 1e6 / dt

            def psi(n):
                return 100 * (b["psi"].get(n, {}).get("some", 0) - a["psi"].get(n, {}).get("some", 0)) / 1e6 / dt

            rates.append({
                "t": s["t"], "dt": dt, "cores": cpu("usage_usec"), "sys": cpu("system_usec"),
                "anon": (b["mem"].get("anon") or 0) / 2**30, "file": (b["mem"].get("file") or 0) / 2**30,
                "mem": (b["mem_cur"] or 0) / 2**30,
                "rd": io_r / 1e6 / dt, "rc": io_rc / 1e6 / dt, "wr": io_wc / 1e6 / dt, "rx": (s["net"][0] - prev["net"][0]) / 1e6 / dt,
                "psi_cpu": psi("cpu"), "psi_io": psi("io"), "psi_mem": psi("memory"), "nlean": nlean,
            })
        prev = s
    return rates, procs


MEAN = ("cores", "sys", "rd", "rc", "wr", "rx", "psi_cpu", "psi_io", "nlean")
PEAK = ("anon", "file", "mem")


def bucket(rates, lo, hi, t0, n=500):
    """Rates in [lo, hi] reduced to at most n points: time-weighted means, maxima for memory."""
    sel = [r for r in rates if lo < r["t"] <= hi + 2.5]
    if len(sel) < 2:
        return None
    width = max((hi - lo) / n, 1e-9)
    groups = {}
    for r in sel:
        groups.setdefault(int((r["t"] - lo) / width), []).append(r)
    out = {k: [] for k in ("t",) + MEAN + PEAK}
    for g in sorted(groups):
        rs = groups[g]
        tot = sum(r["dt"] for r in rs)
        out["t"].append(round(rs[-1]["t"] - t0, 2))
        for k in MEAN:
            out[k].append(round(sum(r[k] * r["dt"] for r in rs) / tot, 3))
        for k in PEAK:
            out[k].append(round(max(r[k] for r in rs), 3))
    return out


# ---------------------------------------------------------------- build log, import graph

UNITS = {"ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0}


def lake_jobs(lines):
    """`✔ [12/345] Built Foundation.X (2.4s)` -> [{name, end, dur, mark}]."""
    jobs = []
    for t, text in lines:
        m = re.match(r"(\S) \[(\d+)/(\d+)\] (\w+) (\S+)(?: \(([^)]*)\))?", text)
        if m and m.group(4) == "Built":
            dur = sum(float(x) * UNITS[u] for x, u in re.findall(r"([\d.]+)\s*(ms|s|m|h)", m.group(6) or ""))
            jobs.append({"name": m.group(5), "end": t, "dur": dur, "mark": m.group(1)})
    return jobs


def import_graph(modules):
    deps = {}
    for m in modules:
        deps[m] = set()
        try:
            with open(os.path.join(ROOT, m.replace(".", "/") + ".lean"), encoding="utf-8") as f:
                for line in f:
                    mm = re.match(r"(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?([\w.«»']+)", line)
                    if mm and mm.group(1) in modules and mm.group(1) != m:
                        deps[m].add(mm.group(1))
        except OSError:
            pass
    return deps


def schedule(dur, deps):
    """Critical path of the import DAG, and the wall time of a greedy schedule on p cores (longest
    remaining chain first, one core per module)."""
    children = {m: [] for m in dur}
    for m, ds in deps.items():
        for d in ds:
            children[d].append(m)
    order, seen = [], set()

    def visit(m):
        stack = [(m, iter(deps[m]))]
        seen.add(m)
        while stack:
            node, it = stack[-1]
            for d in it:
                if d not in seen:
                    seen.add(d)
                    stack.append((d, iter(deps[d])))
                    break
            else:
                order.append(node)
                stack.pop()

    for m in dur:
        if m not in seen:
            visit(m)
    head, via = {}, {}
    for m in order:  # dependencies first
        best = max(deps[m], key=lambda d: head[d], default=None)
        head[m] = dur[m] + (head[best] if best else 0)
        via[m] = best
    tail = {}
    for m in reversed(order):
        tail[m] = dur[m] + max((tail[c] for c in children[m]), default=0)
    last = max(head, key=head.get)
    path = []
    while last:
        path.append(last)
        last = via[last]
    path.reverse()

    def simulate(p):
        import heapq
        pending = {m: len(deps[m]) for m in dur}
        ready = [(-tail[m], m) for m in dur if pending[m] == 0]
        heapq.heapify(ready)
        running, now, done = [], 0.0, 0
        while done < len(dur):
            while ready and len(running) < p:
                _, m = heapq.heappop(ready)
                heapq.heappush(running, (now + dur[m], m))
            now, m = heapq.heappop(running)
            done += 1
            for c in children[m]:
                pending[c] -= 1
                if pending[c] == 0:
                    heapq.heappush(ready, (-tail[c], c))
        return now

    return path, max(head.values()), simulate


def sibling_builds(commit):
    """Builds of the same commit among the runs fetched next to this one: {cores: [record]}."""
    out = {}
    base = os.path.dirname(RUN)
    for name in sorted(os.listdir(base)):
        d = os.path.join(base, name)

        def text(f):
            try:
                with open(os.path.join(d, f), encoding="utf-8", errors="replace") as h:
                    return h.read()
            except OSError:
                return ""

        phases = [json.loads(l) for l in text("phases.jsonl").splitlines() if l.startswith("{")]
        b = next((p for p in phases if p.get("phase") == "build" and "t0" in p and p["rc"] == 0), None)
        if not b or not commit or commit not in text("source.log"):
            continue
        meta = json.loads(text("resmon.meta.json") or "{}")
        m = re.search(r"restricting the build to (\d+) cores", text("build.log"))
        cores = int(m.group(1)) if m else meta.get("ncpu", 0)
        wall = b["t1"] - b["t0"]
        out.setdefault(cores, []).append({"run": name, "cores": cores, "alloc": meta.get("ncpu"), "host": meta.get("host", ""),
                                         "wall": wall, "cpu": b["cpu_usec"] / 1e6, "main": d == RUN})
    return out


def checker_runs():
    """Checkers measured one at a time by `checkers.sbatch` runs fetched next to this one."""
    rows = []
    base = os.path.dirname(RUN)
    for name in sorted(os.listdir(base)):
        if not name.endswith("-checkers"):
            continue
        d = os.path.join(base, name)

        def text(f):
            try:
                with open(os.path.join(d, f), encoding="utf-8", errors="replace") as h:
                    return h.read()
            except OSError:
                return ""

        meta = json.loads(text("resmon.meta.json") or "{}")
        anon = []
        for l in text("resmon.jsonl").splitlines():
            if l.startswith("{"):
                try:
                    x = json.loads(l)
                    anon.append((x["t"], (x["cg"]["mem"].get("anon") or 0) / 2**30))
                except ValueError:
                    pass
        for p in (json.loads(l) for l in text("phases.jsonl").splitlines() if l.startswith("{")):
            if p["phase"] in ("nodeinfo", "toolchain", "bwrap", "export-restore"):
                continue
            log = text(p["phase"] + ".log")
            t0 = p.get("t0") or float((re.search(r"# start ([\d.]+)", log) or [0, "0"])[1])
            rows.append({"run": name, "checker": p["phase"], "wall": p["t1"] - t0, "cpu": p.get("cpu_usec", 0) / 1e6 or None,
                         "rc": p.get("rc"), "peak": max((a for t, a in anon if t0 <= t <= p["t1"] + 2), default=None),
                         "watchdog": "watchdog:" in log, "alloc": meta.get("ncpu"), "host": meta.get("host", ""), "log": log})
    return rows


def related_runs():
    """Other runs fetched next to this one that the report quotes: the latest diagnosis of
    `leanchecker-paranoid`, and the latest `lake check` without `--paranoid`."""
    out = {}
    base = os.path.dirname(RUN)
    for name in sorted(os.listdir(base)):
        d = os.path.join(base, name)

        def text(f):
            try:
                with open(os.path.join(d, f), encoding="utf-8", errors="replace") as h:
                    return h.read()
            except OSError:
                return ""

        if d == RUN:
            continue
        if name.endswith("-diag_paranoid") and "exit code with the shim" in text("evidence.log"):
            out["diag"] = {"run": name, "log": text("evidence.log")}
        log = text("check.log")
        m = re.search(r"\+ lake check(.*)", log)
        phases = [json.loads(l) for l in text("phases.jsonl").splitlines() if l.startswith("{")]
        c = next((p for p in phases if p.get("phase") == "check" and "t0" in p), None)
        if m and "--paranoid" not in m.group(1) and c:
            out["plain"] = {"run": name, "log": log, "rc": c["rc"], "wall": c["t1"] - c["t0"],
                            "axioms": next((l.split("] ", 1)[1] for l in log.splitlines() if "] Uses axioms" in l), "")}
    return out


# ---------------------------------------------------------------- formatting helpers

def esc(x):
    return html.escape(str(x))


def fmt_dur(s):
    if s is None:
        return "–"
    if s < 60:
        return f"{s:.1f} 秒"
    s = round(s)
    if s < 3600:
        return f"{int(s // 60)} 分 {int(s % 60):02d} 秒"
    return f"{int(s // 3600)} 時間 {int(s % 3600 // 60):02d} 分"


def fmt_num(x, digits=1):
    return "–" if x is None else f"{x:,.{digits}f}"


def fmt_bytes_mb(mb):
    if mb is None:
        return "–"
    return f"{mb / 1000:,.1f} GB" if mb >= 1000 else f"{mb:,.0f} MB"


PHASE_JA = {
    "nodeinfo": "ノード情報の取得", "toolchain": "ツールチェーンの展開", "bwrap": "bubblewrap の準備",
    "source": "ソースの取得", "deps-fetch": "依存の取得", "deps-save": "依存を tar で保存",
    "deps-restore": "依存を tar から復元", "deps-verify": "Mathlib の検証", "build": "ビルド",
    "build-noop": "再ビルド (変更なし)", "build-save": "ビルド成果物を保存", "build-restore": "ビルド成果物を復元",
    "export": "エクスポートの保存", "check": "lake check --paranoid", "check-plain": "lake check", "sizes": "サイズ集計",
}

CHECKER_COMM = {"Lean default": "leanchecker", "Lean paranoid": "leanchecker-par", "lean4lean": "lean4lean",
                "nanoda": "nanoda_bin", "con-leche": "con-leche", "con-ron": "con-ron"}


def bars(rows, unit, fmt=lambda v: f"{v:,.1f}"):
    """rows: [(label, value, tooltip, note)] -> HTML bar list; one series, so no legend."""
    top = max((v for _, v, _, _ in rows), default=0) or 1
    out = ['<div class="bars">']
    for label, v, tip, note in rows:
        out.append(
            f'<div class="bar-row" tabindex="0" data-tip="{esc(tip)}"><div class="bar-label" title="{esc(label)}">{esc(label)}</div>'
            f'<div class="bar-track"><div class="bar" style="width:{100 * v / top:.2f}%"></div></div>'
            f'<div class="bar-value">{fmt(v)} {unit}{" " + esc(note) if note else ""}</div></div>')
    out.append("</div>")
    return "".join(out)


def table(head, rows, num_from=1):
    out = ['<div class="table-wrap"><table><thead><tr>']
    out += [f'<th class="{"num" if i >= num_from else ""}">{h}</th>' for i, h in enumerate(head)]
    out.append("</tr></thead><tbody>")
    for r in rows:
        out.append("<tr>" + "".join(f'<td class="{"num" if i >= num_from else ""}">{c}</td>' for i, c in enumerate(r)) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def log_block(title, text, limit=4000):
    lines = text.splitlines()
    note = ""
    if len(lines) > limit:
        cut = len(lines) - limit
        lines = lines[: limit // 4] + [f"… ({cut:,} 行を省略。全文は同じディレクトリのファイルを参照) …"] + lines[-(limit - limit // 4):]
        note = f"(全 {len(lines) + cut - 1:,} 行のうち一部)"
    return f'<details class="log"><summary>{esc(title)} <span class="muted">{len(text.splitlines()):,} 行 {note}</span></summary><pre>{esc(chr(10).join(lines))}</pre></details>'


def redact(page):
    """The page with what identifies the account removed: RIKYU user and project IDs, the numeric
    user and group IDs, and IPv4 addresses (the Lustre servers in `df`)."""
    ids = set(re.findall(r"(?:UserId|GroupId)=\w+\((\d+)\)", page)) | set(re.findall(r"\buid=(\d{4,})\b", page))
    page = re.sub(r"\brku\d{5}\b", "USER", page)
    page = re.sub(r"\brkp\d{5}\b", "PROJECT", page)
    for n in sorted(ids, key=len, reverse=True):
        page = re.sub(rf"\b{n}\b", "ID", page)
    page = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "IP", page)
    return page.replace("<!--PUBLIC-->", '<p class="muted">公開用の版です。ログ中のアカウント名・課題 ID・数値 ID・IP アドレスは USER / PROJECT / ID / IP に置き換えています。</p>')


# ---------------------------------------------------------------- main

def main():
    meta = json.loads(read("resmon.meta.json") or "{}")
    tick, ncpu = meta.get("tick", 100), meta.get("ncpu", 32)
    samples = load_jsonl("resmon.jsonl")
    phases, interrupted = [], []
    for p in load_jsonl("phases.jsonl"):
        if "t0" in p:
            phases.append(p)
        elif p.get("interrupted"):
            # A phase cut short by the time limit or scancel: its start is in its log, and its CPU time
            # is taken from the samples.
            interrupted.append(p["phase"])
            m = re.search(r"# start ([\d.]+)", read(p["phase"] + ".log"))
            inside = [s for s in samples if m and float(m.group(1)) <= s["t"] <= p["t1"]]
            if len(inside) >= 2:
                used = {k: (inside[-1]["cg"]["cpu"].get(k) or 0) - (inside[0]["cg"]["cpu"].get(k) or 0) for k in ("usage_usec", "user_usec", "system_usec")}
                phases.append({"phase": p["phase"], "t0": float(m.group(1)), "t1": p["t1"], "rc": None, "ncpu": ncpu,
                               "cpu_usec": used["usage_usec"], "user_usec": used["user_usec"], "sys_usec": used["system_usec"]})
    if not phases or len(samples) < 2:
        sys.exit("no phases or samples in " + RUN)
    rates, procs = digest(samples, load_jsonl("procs.jsonl"), tick)
    t0, t_end = phases[0]["t0"], max(phases[-1]["t1"], samples[-1]["t"])
    by_name = {p["phase"]: p for p in phases}
    exit_code = read("exit_code").strip()
    running = exit_code == ""
    charts = {}
    bands = [[PHASE_JA.get(p["phase"], p["phase"]), round(p["t0"] - t0, 2), round(p["t1"] - t0, 2)] for p in phases]

    def add_charts(prefix, lo, hi, which):
        b = bucket(rates, lo, hi, t0)
        if not b:
            return ""
        x0, x1 = round(lo - t0, 2), round(hi - t0, 2)
        spec = {
            "cpu": ("CPU 使用コア数", "コア", [("合計 (ユーザー + カーネル)", "s1", "cores"), ("うちカーネル (sys)", "s2", "sys")], {"y": ncpu, "label": f"割当 {ncpu} コア"}),
            "lean": ("同時に動いている lean プロセス数", "個", [("lean プロセス", "s1", "nlean")], None),
            "mem": ("メモリ (ジョブの cgroup)", "GiB", [("プロセスのメモリ (anon)", "s1", "anon"), ("ページキャッシュ (file)", "s2", "file")], None),
            "io": ("ファイル I/O (ジョブのプロセス合計)", "MB/s", [("書き込み (write)", "s1", "wr"), ("読み出し (read)", "s2", "rc"), ("うちストレージから実際に読んだ分", "s3", "rd")], None),
            "net": ("ネットワーク受信 (ノード全体)", "MB/s", [("受信", "s1", "rx")], None),
            "psi": ("待ち時間の割合 (PSI some)", "%", [("CPU 待ち", "s1", "psi_cpu"), ("I/O 待ち", "s2", "psi_io")], None),
        }
        out = []
        for w in which:
            title, unit, series, ref = spec[w]
            key = f"{prefix}-{w}"
            charts[key] = {"x0": x0, "x1": x1, "t": b["t"], "unit": unit, "ref": ref, "phases": bands,
                           "series": [{"name": n, "color": c, "v": b[k]} for n, c, k in series]}
            out.append(f'<figure class="chart"><figcaption>{title} <span class="muted">[{unit}]</span></figcaption><div class="plot" data-chart="{key}"></div></figure>')
        return "".join(out)

    # ---- phases table
    interval = meta.get("interval", 2)
    phase_rows, phase_stats = [], {}
    max_wall = max(p["t1"] - p["t0"] for p in phases)
    for p in phases:
        wall, cpu = p["t1"] - p["t0"], p["cpu_usec"] / 1e6
        rs = [r for r in rates if p["t0"] + interval < r["t"] <= p["t1"]]  # samples lying wholly inside the phase
        st = {"wall": wall, "cpu": cpu, "avg": cpu / wall if wall > 0 else 0, "sys": 100 * p["sys_usec"] / p["cpu_usec"] if p["cpu_usec"] else 0,
              "mem": max((r["mem"] for r in rs), default=None), "anon": max((r["anon"] for r in rs), default=None),
              "wr": sum(r["wr"] * r["dt"] for r in rs) if rs else None, "rd": sum(r["rd"] * r["dt"] for r in rs) if rs else None,
              "rc": sum(r["rc"] * r["dt"] for r in rs) if rs else None, "rx": sum(r["rx"] * r["dt"] for r in rs) if rs else None,
              "psi_cpu": sum(r["psi_cpu"] * r["dt"] for r in rs) / sum(r["dt"] for r in rs) if rs else None,
              "psi_io": sum(r["psi_io"] * r["dt"] for r in rs) / sum(r["dt"] for r in rs) if rs else None}
        phase_stats[p["phase"]] = st
        ok = "✓" if p["rc"] == 0 else ("中断" if p["rc"] is None else f"✗ ({p['rc']})")
        phase_rows.append([
            f'<div class="nowrap">{esc(PHASE_JA.get(p["phase"], p["phase"]))}</div><div class="muted mono">{esc(p["phase"])}</div>',
            f'<div class="cellbar"><span style="width:{100 * wall / max_wall:.1f}%"></span></div>{fmt_dur(wall)}',
            fmt_num(cpu), fmt_num(st["avg"]), f'{st["sys"]:.0f}%',
            fmt_num(st["anon"]), fmt_num(st["mem"]), fmt_bytes_mb(st["wr"]), fmt_bytes_mb(st["rc"]), fmt_bytes_mb(st["rd"]),
            ok])
    phase_table = table(["フェーズ", "経過時間", "CPU 時間 [秒]", f"平均コア数<br>(割当 {ncpu})", "うちカーネル<br>時間",
                         "プロセス<br>メモリ最大 [GiB]", "cgroup<br>メモリ最大 [GiB]", "書き込み<br>(write)", "読み出し<br>(read)", "うち実際の<br>ストレージ読み", "結果"], phase_rows)

    # ---- build
    build_html = ""
    b = by_name.get("build")
    facts = {}
    jobs = lake_jobs(log_lines("build")) if b else []
    mods = {j["name"]: j for j in jobs if j["name"].startswith("Foundation")}
    if mods:
        for pr in procs:
            if pr["comm"] == "lean" and b["t0"] - 3 <= pr["first"] <= b["t1"] + 3:
                m = re.search(r"/Foundation/((?:Foundation/)?[^\s]*?)\.lean\b", pr["cmd"])
                name = m.group(1).replace("/", ".") if m else None
                if name in mods:
                    mods[name].update(cpu=pr["cpu"], rss=pr["rss"] / 2**20, thr=pr["thr"])
        dur = {m: j["dur"] for m, j in mods.items()}
        deps = import_graph(set(dur))
        path, crit, simulate = schedule(dur, deps)
        wall = b["t1"] - b["t0"]
        noop = by_name.get("build-noop")
        overhead = (noop["t1"] - noop["t0"]) if noop else 0.0
        total = sum(dur.values())
        cpu_known = [j for j in mods.values() if "cpu" in j]
        facts = {"modules": len(mods), "jobs": len(jobs), "sum": total, "crit": crit, "wall": wall, "overhead": overhead,
                 "warn": sum(j["mark"] == "⚠" for j in jobs), "cpu": b["cpu_usec"] / 1e6}
        on_path = set(path)
        top = sorted(mods.values(), key=lambda j: -j["dur"])[:25]
        rows = [(j["name"].replace("Foundation.", "", 1), j["dur"],
                 f'{j["name"]}\nLake 計測 {j["dur"]:.1f} 秒' + (f'\nCPU {j["cpu"]:.1f} 秒 / 最大 RSS {j["rss"]:.1f} GiB / {j["thr"]} スレッド' if "cpu" in j else "")
                 + ("\nクリティカルパス上" if j["name"] in on_path else ""),
                 "◆" if j["name"] in on_path else "") for j in top]
        commit = next((x.split()[0] for _, x in log_lines("source") if re.match(r"[0-9a-f]{40} ", x)), "")
        measured = sibling_builds(commit)
        facts["measured"] = {c: [round(r["wall"], 1) for r in rs] for c, rs in measured.items()}
        sim_rows = []
        slowest = max((r["wall"] for rs in measured.values() for r in rs), default=1)
        for p in sorted(set((1, 2, 4, 8, 16, 32, 64, 144)) | set(measured)):
            est = simulate(p) + overhead
            rs = measured.get(p, [])
            if not rs:
                sim_rows.append([f"{p}", fmt_dur(est), "–", "–", "–", "–", ""])
            for r in rs:
                gp = {32: 1, 64: 2, 96: 3, 144: 4}.get(r["alloc"], 1)
                sim_rows.append([f"{p}", fmt_dur(est),
                                 f'<div class="cellbar"><span style="width:{100 * r["wall"] / slowest:.1f}%"></span></div>{fmt_dur(r["wall"])}',
                                 fmt_num(r["cpu"], 0), fmt_num(r["cpu"] / r["wall"]), f'{r["wall"] * gp * YEN_PER_GPU_HOUR / 3600:,.0f} 円',
                                 f'{esc(r["host"])} / 割当 {r["alloc"]} コア (GPU {gp})' + (" ← このレポートのジョブ" if r["main"] else "")])
        path_rows = [[esc(m), fmt_num(dur[m]), fmt_num(mods[m].get("cpu")), fmt_num(mods[m].get("rss"))] for m in path if dur[m] >= 1.0]
        heavy = sorted(cpu_known, key=lambda j: -j.get("rss", 0))[:1]
        build_html = f"""
<section id="build"><h2>ビルドの詳細</h2>
<p class="lead">Mathlib はキャッシュから取得し、Foundation の <strong>{len(mods):,}</strong> モジュールをソースからビルドしました。
経過時間 <strong>{fmt_dur(wall)}</strong>、CPU 時間 {fmt_num(b["cpu_usec"] / 1e6, 0)} 秒
(平均 {b["cpu_usec"] / 1e6 / wall:.1f} コア、{ncpu} コア中 {100 * b["cpu_usec"] / 1e6 / wall / ncpu:.0f}%)。
モジュールごとの Lake 計測時間の合計は {fmt_dur(total)}、import グラフ上の最長経路 (クリティカルパス) は <strong>{fmt_dur(crit)}</strong> です。</p>
<div class="grid2">{add_charts("build", b["t0"], b["t1"], ("cpu", "lean", "mem", "psi"))}</div>
<h3>時間のかかったモジュール (上位 25)</h3>
<p class="muted">Lake が報告した各モジュールのビルド時間。◆ はクリティカルパス上のモジュール。</p>
{bars(rows, "秒")}
<h3>コア数とビルド時間</h3>
<p class="muted">「見積り」は、このジョブで実測したモジュール別時間と import グラフから、残りの経路が長いモジュールを優先するスケジューラで p コアを使った場合のビルド時間を計算したもの
(1 モジュール 1 コアと仮定し、Lake の起動・トレース確認の固定時間 {overhead:.1f} 秒を加算)。クリティカルパスより短くはなりません。
「実測」は同じコミットを別ジョブでビルドした結果で、32 コア未満は 1 GPU の割当の中で <span class="mono">taskset</span> と <span class="mono">LEAN_NUM_THREADS</span> によりコア数を制限しています。
費用はビルド時間 × GPU 数 × {YEN_PER_GPU_HOUR} 円/時。</p>
{table(["コア数", "見積り", "実測ビルド時間", "CPU 時間 [秒]", "平均コア数", "ビルド分の費用", "ノード / 割当"], sim_rows)}
<details class="log"><summary>クリティカルパスのモジュール一覧 <span class="muted">全 {len(path)} モジュールのうち 1 秒以上の {len(path_rows)} 個、import の順</span></summary>
{table(["モジュール", "Lake 計測 [秒]", "CPU [秒]", "最大 RSS [GiB]"], path_rows)}</details>
</section>"""
        facts["sim"] = {p: simulate(p) + overhead for p in (1, 8, 16, 32, 64, 144)}
        facts["path"] = path
        facts["max_rss"] = heavy[0]["rss"] if heavy else None

    # ---- check
    related = related_runs()
    m = re.search(r"\+ lake check(.*)", read("check.log"))
    check_cmd = ("lake check " + m.group(1).strip()).strip() if m else "lake check --paranoid"
    PHASE_JA["check"] = check_cmd
    check_html = ""
    c = by_name.get("check")
    c_end = c["t1"] if c else (t_end if "check" in interrupted or (running and read("phase").strip() == "check") else None)
    lines = log_lines("check")
    if lines and c_end:
        c_t0 = c["t0"] if c else float(re.search(r"# start ([\d.]+)", read("check.log")).group(1))
        marks = [(t, x) for t, x in lines if re.match(r"Running .+ on solution", x)]
        cprocs = [p for p in procs if c_t0 - 3 <= p["first"] <= c_end + 3]
        # Lake's own two messages reach the log late (its stdout is a pipe, flushed with the next one), so
        # the first two steps are timed by the sandboxed `lake check` process that builds and exports.
        exporter = next((p for p in cprocs if p["comm"] == "lake" and p["cmd"].endswith("/lake check")), None)
        first_run = marks[0][0] if marks else c_end - c_t0
        if exporter:
            split = max(0.0, exporter["first"] - c_t0 - interval / 2)
            marks = [(0.0, "Resolving dependencies"), (split, "Building and exporting")] + marks
        else:
            marks = [(0.0, "Resolving dependencies and exporting")] + marks
        verdict = {}
        for _, x in lines:
            m = re.match(r"(.+?) kernel (accepts|rejected) the solution", x)
            if m:
                verdict[m.group(1)] = m.group(2)
        errors = [x for _, x in lines if x.startswith("error:")]
        rows, bar_rows = [], []
        for i, (t, x) in enumerate(marks):
            end = marks[i + 1][0] if i + 1 < len(marks) else c_end - c_t0
            name = re.sub(r"^Running (.+?) kernel on solution$", r"\1", x)
            comm = CHECKER_COMM.get(name)
            ps = [exporter] if x.startswith("Building") and exporter else [p for p in cprocs if p["comm"] == comm and t - 3 <= p["first"] - c_t0 <= end + 3]
            cpu = sum(p["cpu"] for p in ps) if ps else None
            rss = max((p["rss"] for p in ps), default=None)
            thr = max((p["thr"] for p in ps), default=None)
            v = verdict.get(name)
            label = {"Resolving dependencies": "依存の解決 (lake resolve-deps)", "Building and exporting": "ビルド確認とエクスポート",
                     "Resolving dependencies and exporting": "依存の解決・ビルド確認・エクスポート"}.get(x, name)
            res = "" if name not in CHECKER_COMM else ('<span class="ok">✓ 合格</span>' if v == "accepts" else ('<span class="bad">✗ 失敗</span>' if v == "rejected" else ("中断 (判定なし)" if not running else "実行中")))
            rows.append([esc(label), fmt_dur(end - t), fmt_num(cpu), fmt_num(cpu / (end - t), 1) if cpu and end > t else "–",
                         fmt_num(rss / 2**20 if rss else None), str(thr or "–"), res])
            bar_rows.append((label, end - t, f"{label}\n{fmt_dur(end - t)}" + (f"\nCPU {cpu:.0f} 秒 / 最大 RSS {rss / 2**20:.1f} GiB" if cpu else ""),
                             "✗" if v == "rejected" else ""))
        facts["check"] = {"verdict": verdict, "errors": errors, "wall": c_end - c_t0}
        axioms = next((x for _, x in lines if x.startswith("Uses axioms")), "")
        plain = related.get("plain")
        plain_html = "" if not plain else f"""
<h3>参考: <span class="mono">--paranoid</span> なしの <span class="mono">lake check</span></h3>
<p>別ジョブ (<span class="mono">{esc(plain["run"])}</span>) で、保存済みのビルドを復元して Lean 本体のカーネルだけで検査した結果:
{'<span class="ok">✓ 合格 (終了コード 0)</span>' if plain["rc"] == 0 else f'<span class="bad">✗ 終了コード {plain["rc"]}</span>'}、経過時間 {fmt_dur(plain["wall"])}。
<span class="mono">{esc(plain["axioms"])}</span></p>"""
        extra = checker_runs()
        extra_html = ""
        if extra:
            erows = []
            for r in extra:
                gp = {32: 1, 64: 2, 96: 3, 144: 4}.get(r["alloc"], 1)
                if r["rc"] == 0:
                    res = '<span class="ok">✓ 合格</span>'
                elif r["watchdog"]:
                    res = '<span class="bad">✗ メモリ上限の 95% に達したため打ち切り</span>'
                elif r["rc"] is None:
                    res = '<span class="bad">✗ 時間切れで中断</span>'
                else:
                    res = f'<span class="bad">✗ 終了コード {r["rc"]}</span>'
                erows.append([esc(r["checker"]), fmt_dur(r["wall"]), fmt_num(r["cpu"], 0), fmt_num(r["cpu"] / r["wall"]) if r["cpu"] else "–",
                              fmt_num(r["peak"]), res, f'{esc(r["host"])} / {r["alloc"]} コア・{gp * 400} GB (GPU {gp})'])
            extra_html = f"""
<h3>チェッカー単体の追加測定 (別ジョブ)</h3>
<p class="muted">保存したエクスポートに対して、チェッカーを 1 つずつ Lake と同じ形のサンドボックス内で直接実行したもの (<span class="mono">rikyu/checkers.sbatch</span>)。
プロセスメモリが割当上限の 95% に達したら打ち切ります。</p>
{table(["チェッカー", "経過時間", "CPU 時間 [秒]", "平均コア数", "プロセスメモリ最大 [GiB]", "結果", "ノード / 割当"], erows)}"""
        check_html = f"""
<section id="check"><h2>{esc(check_cmd)} の詳細</h2>
<p class="lead">サンドボックス (bubblewrap) 内で依存解決・ビルド・エクスポートを行い、エクスポートを各チェッカーで順番に検査します。
チェッカーは 1 つずつ順に実行されます。下の表の CPU・メモリは 2 秒間隔のサンプルによる値です。</p>
{bars(bar_rows, "", fmt_dur)}
{table(["ステップ", "経過時間", "CPU 時間 [秒]", "平均コア数", "最大 RSS [GiB]", "スレッド数 (最大)", "判定"], rows)}
{"<p>" + esc(axioms) + "</p>" if axioms else ""}
{"".join(f'<p class="bad">{esc(e)}</p>' for e in errors)}
{plain_html}
{extra_html}
<div class="grid2">{add_charts("check", c_t0, c_end, ("cpu", "mem", "io", "psi"))}</div>
</section>"""

    # ---- dependencies
    deps_html = ""
    d = by_name.get("deps-fetch")
    if d:
        deps_html = f"""
<section id="deps"><h2>依存取得の詳細</h2>
<p class="lead"><span class="mono">lake exe cache get</span> は依存パッケージの git clone、<span class="mono">cache</span> 実行ファイルのビルド、
Mathlib キャッシュのダウンロードと展開を行います ({fmt_dur(d["t1"] - d["t0"])})。</p>
<div class="grid2">{add_charts("deps", d["t0"], d["t1"], ("cpu", "net", "io", "mem"))}</div></section>"""

    # ---- overview
    overview = add_charts("all", t0, t_end, ("cpu", "mem", "io", "net"))

    # ---- sacct, cost, environment
    sacct = [l.split("|") for l in read("sacct.txt").splitlines() if "|" in l]
    acct = dict(zip(sacct[0], sacct[1])) if len(sacct) > 1 else {}
    batch = dict(zip(sacct[0], sacct[2])) if len(sacct) > 2 else {}
    gpus = int(re.search(r"gres/gpu=(\d+)", acct.get("AllocTRES", "gres/gpu=1")).group(1))
    elapsed = int(acct.get("ElapsedRaw") or 0) or (t_end - t0)
    cost = elapsed * gpus * YEN_PER_GPU_HOUR / 3600
    node = read("nodeinfo.log")

    def grab(pattern):
        m = re.search(pattern, node)
        return m.group(1).strip() if m else "–"

    peak_mem = max(r["mem"] for r in rates)
    peak_anon = max(r["anon"] for r in rates)
    total_cpu = ((samples[-1]["cg"]["cpu"].get("usage_usec") or 0) - (samples[0]["cg"]["cpu"].get("usage_usec") or 0)) / 1e6
    env_rows = [
        ["ジョブ", f'{esc(acct.get("JobID", read("jobid").strip()))} ({esc(acct.get("JobName", ""))}) — {esc(acct.get("State", "実行中" if running else ""))}'],
        ["ノード", f'{esc(meta.get("host", ""))}: {esc(grab(r"Model name:\s*(.+)"))}, {meta.get("node_cpus", "")} コア, メモリ {esc(grab(r"Mem:\s+(\d+)"))} GiB, ページサイズ {esc(grab(r"== page size\]?\s*\n\[[^\]]*\] (\d+)"))} バイト'],
        ["割当", f'GPU {gpus} 基 / {ncpu} コア (CPU {meta.get("cpus", ["?"])[0]}–{meta.get("cpus", ["?"])[-1]}) / メモリ {esc(re.search(r"mem=(\w+)", acct.get("AllocTRES", "mem=?")).group(1))}'],
        ["OS / カーネル", esc(grab(r"\] (Linux \S+ \S+)"))],
        ["作業場所", "計算ノードのスクラッチ <span class='mono'>/tmp</span> (NVMe, xfs)。ログとキャッシュ tar はグループ領域 <span class='mono'>/data1</span> (Lustre, HDD)"],
        ["ツールチェーン", esc(next((x for _, x in log_lines("toolchain") if x.startswith("Lean (version")), "–"))],
        ["ソース", esc(next((x for _, x in log_lines("source") if re.match(r"[0-9a-f]{40} ", x)), "–"))],
        ["期間", f'{esc(acct.get("Start", ""))} → {esc(acct.get("End", ""))}'],
    ]

    # ---- verdicts and tiles
    ck = facts.get("check", {})
    build_ok = b is not None and b["rc"] == 0
    check_rc = c["rc"] if c else None
    n_ok = sum(v == "accepts" for v in ck.get("verdict", {}).values())
    n_all = len(ck.get("verdict", {}))
    if check_rc == 0:
        check_badge = f'<span class="badge ok">✓ {check_cmd}: 合格</span>'
    elif check_rc is None and n_ok == n_all:
        check_badge = f'<span class="badge warn">… {check_cmd}: 未完了</span>'
    else:
        rest = "、残りはジョブ中断で未実行" if check_rc is None else ""
        check_badge = f'<span class="badge bad">✗ {check_cmd}: 不合格 (判定の出たチェッカー {n_all} 個中 {n_ok} 個が合格{rest})</span>'
    if related.get("plain"):
        ok = related["plain"]["rc"] == 0
        check_badge += f'<span class="badge {"ok" if ok else "bad"}">{"✓" if ok else "✗"} lake check (--paranoid なし、別ジョブ): {"合格" if ok else "不合格"}</span>'
    build_badge = '<span class="badge ok">✓ ビルド: 成功</span>' if build_ok else '<span class="badge bad">✗ ビルド: 失敗または未実行</span>'
    tiles = [
        ("ジョブ全体", fmt_dur(elapsed), f"GPU {gpus} 基 × {elapsed / 3600:.2f} 時間"),
        ("Foundation のビルド", fmt_dur(facts["wall"]) if facts.get("wall") else "–", f'{facts.get("modules", 0):,} モジュール / 平均 {facts["cpu"] / facts["wall"]:.1f} コア' if facts.get("wall") else ""),
        (check_cmd, fmt_dur(ck["wall"]) if ck.get("wall") else "–", f"判定の出た {n_all} チェッカー中 {n_ok} 個合格" if n_all else ""),
        ("メモリ最大", f"{peak_anon:.0f} GiB", f"ページキャッシュ込み {peak_mem:.0f} GiB / 割当 {gpus * 400} GB"),
        ("CPU 時間 [コア時間]", f"{total_cpu / 3600:.2f}", f"割当 {ncpu * elapsed / 3600:.1f} コア時間の {100 * total_cpu / (ncpu * elapsed):.0f}%"),
        ("費用 (概算)", f"{cost:,.0f} 円", f"{YEN_PER_GPU_HOUR} 円 / GPU 時間"),
    ]
    tiles_html = "".join(f'<div class="tile"><div class="tile-label">{esc(l)}</div><div class="tile-value">{esc(v)}</div><div class="tile-sub">{esc(s)}</div></div>' for l, v, s in tiles)

    gpu = [s["gpu"] for s in samples if s.get("gpu")]
    gpu_util = max((float(g[0][1]) for g in gpu if g and g[0][1].replace(".", "").isdigit()), default=None)
    logs = "".join(log_block(f"{p['phase']}.log — {PHASE_JA.get(p['phase'], '')}", read(p["phase"] + ".log")) for p in phases)
    for name in interrupted:
        logs += log_block(f"{name}.log (中断)", read(name + ".log"))
    logs += log_block("job.log", read("job.log")) + log_block("sacct.txt", read("sacct.txt"))
    if related.get("diag"):
        logs += log_block(f'leanchecker-paranoid の診断 (別ジョブ {related["diag"]["run"]} の evidence.log)', related["diag"]["log"])
    for r in checker_runs():
        logs += log_block(f'{r["checker"]} 単体 (別ジョブ {r["run"]} の {r["checker"]}.log)', r["log"])
    if related.get("plain"):
        logs += log_block(f'--paranoid なしの lake check (別ジョブ {related["plain"]["run"]} の check.log)', related["plain"]["log"])
    analysis = read("analysis.html")

    with open(os.path.join(RUN, "facts.json"), "w") as f:
        json.dump({"phases": phase_stats, "build": {k: v for k, v in facts.items() if k != "check"}, "check": ck, "elapsed": elapsed,
                   "cost": cost, "peak_mem": peak_mem, "peak_anon": peak_anon, "gpu_util_max": gpu_util}, f, ensure_ascii=False, indent=1, default=str)

    page = TEMPLATE
    for key, val in {
        "%TITLE%": f"RIKYU ビルドレポート: {os.path.basename(RUN)}",
        "%RUN%": esc(os.path.basename(RUN)), "%BADGES%": build_badge + check_badge, "%TILES%": tiles_html,
        "%ANALYSIS%": analysis or '<p class="muted">(分析は未記入です)</p>',
        "%PHASES%": phase_table, "%OVERVIEW%": overview, "%BUILD%": build_html, "%CHECK%": check_html, "%DEPS%": deps_html,
        "%ENV%": table(["項目", "内容"], env_rows, num_from=9), "%LOGS%": logs,
        "%GPU%": f"GPU 使用率の最大値は {gpu_util:.0f}% でした (30 秒ごとに nvidia-smi で記録)。" if gpu_util is not None else "",
        "%DATA%": json.dumps({"charts": charts}, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/"),
    }.items():
        page = page.replace(key, val)
    out = os.path.join(RUN, "report.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"wrote {out} ({os.path.getsize(out) / 1e6:.1f} MB)")
    if PUBLIC:
        os.makedirs(os.path.dirname(PUBLIC), exist_ok=True)
        with open(PUBLIC, "w", encoding="utf-8") as f:
            f.write(redact(page))
        print(f"wrote {PUBLIC} (redacted for publishing)")


TEMPLATE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%TITLE%</title>
<style>
:root {
  color-scheme: light;
  --page: #f9f9f9; --surface: #ffffff; --ink: #191919; --ink2: #666666; --grid: #e7e7e7; --axis: #c2c2c2;
  --border: rgba(11,11,11,0.10); --band: rgba(11,11,11,0.035);
  --s1: #257de0; --s2: #f47230; --s3: #00b894;
  --good: #0aac23; --good-ink: #006c10; --critical: #dc3c3d; --warning: #fbb315; --wash: rgba(37,125,224,0.10);
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink2: #9c9c9c; --grid: #303030; --axis: #474747;
    --border: rgba(255,255,255,0.10); --band: rgba(255,255,255,0.045);
    --s1: #338ced; --s2: #e76624; --s3: #00a888;
    --good-ink: #53c556; --critical: #eb6263; --wash: rgba(51,140,237,0.14);
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--ink); font: 15px/1.7 system-ui, -apple-system, "Segoe UI", "Hiragino Sans", "Noto Sans JP", sans-serif; }
main { max-width: 1120px; margin: 0 auto; padding: 32px 20px 80px; }
h1 { font-size: 26px; line-height: 1.3; margin: 0 0 4px; }
h2 { font-size: 20px; margin: 0 0 12px; }
h3 { font-size: 16px; margin: 28px 0 6px; }
section { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 22px 24px; margin-top: 20px; }
p { margin: 8px 0; max-width: 78ch; }
.lead { max-width: 86ch; }
.muted { color: var(--ink2); font-size: 13px; font-weight: 400; }
.mono, pre, code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12.5px; }
.badges { display: flex; flex-wrap: wrap; gap: 8px; margin: 14px 0 4px; }
.badge { display: inline-block; padding: 4px 12px; border-radius: 999px; border: 1px solid var(--border); background: var(--surface); font-weight: 600; font-size: 14px; }
.badge.ok::first-letter, .ok { color: var(--good-ink); }
.badge.bad::first-letter, .bad { color: var(--critical); }
.ok, .bad { font-weight: 600; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-top: 16px; }
.tile { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
.tile-label { color: var(--ink2); font-size: 13px; }
.tile-value { font-size: 24px; font-weight: 600; line-height: 1.3; margin-top: 2px; }
.tile-sub { color: var(--ink2); font-size: 12px; line-height: 1.4; margin-top: 2px; }
.grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 8px 24px; margin-top: 8px; }
figure.chart { margin: 10px 0 0; min-width: 0; }
figure.chart figcaption { font-weight: 600; font-size: 14px; }
.plot { position: relative; }
.plot svg { display: block; width: 100%; height: auto; overflow: visible; }
.plot svg:focus-visible { outline: 2px solid var(--s1); outline-offset: 2px; }
.legend { display: flex; flex-wrap: wrap; gap: 4px 16px; font-size: 12.5px; color: var(--ink2); margin: 2px 0 0; }
.legend span::before { content: ""; display: inline-block; width: 14px; height: 2px; background: var(--c); vertical-align: middle; margin-right: 6px; border-radius: 1px; }
svg text { fill: var(--ink2); font-size: 11px; font-variant-numeric: tabular-nums; }
.table-wrap { overflow-x: auto; margin-top: 8px; }
table { border-collapse: collapse; width: 100%; font-size: 12.5px; }
th, td { text-align: left; padding: 6px 7px; border-bottom: 1px solid var(--grid); vertical-align: top; }
.nowrap { white-space: nowrap; }
th { color: var(--ink2); font-weight: 500; font-size: 12px; line-height: 1.35; vertical-align: bottom; white-space: nowrap; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.cellbar { height: 4px; background: var(--grid); border-radius: 2px; margin-bottom: 2px; min-width: 64px; }
.cellbar span { display: block; height: 4px; background: var(--s1); border-radius: 2px; min-width: 1px; }
.bars { display: grid; gap: 4px; margin-top: 8px; }
.bar-row { display: grid; grid-template-columns: minmax(140px, 34%) 1fr minmax(96px, auto); gap: 10px; align-items: center; font-size: 12.5px; border-radius: 4px; padding: 1px 2px; }
.bar-row:hover, .bar-row:focus-visible { background: var(--band); outline: none; }
.bar-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: rtl; text-align: left; }
.bar-track { height: 14px; }
.bar { height: 14px; background: var(--s1); border-radius: 0 4px 4px 0; min-width: 2px; }
.bar-value { font-variant-numeric: tabular-nums; white-space: nowrap; }
details.log { border-top: 1px solid var(--grid); padding: 6px 0; }
details.log summary { cursor: pointer; font-weight: 600; font-size: 14px; }
details.log pre { max-height: 480px; overflow: auto; background: var(--page); border: 1px solid var(--border); border-radius: 6px; padding: 10px 12px; margin: 8px 0 4px; white-space: pre; line-height: 1.45; }
#tip { position: fixed; z-index: 10; pointer-events: none; background: var(--surface); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 4px 16px rgba(0,0,0,0.18); padding: 8px 10px; font-size: 12.5px; line-height: 1.5; max-width: 420px; white-space: pre-line; }
#tip .tip-head { color: var(--ink2); margin-bottom: 2px; }
#tip .tip-row { display: flex; gap: 8px; align-items: baseline; white-space: nowrap; }
#tip .tip-row::before { content: ""; width: 12px; height: 2px; background: var(--c); align-self: center; border-radius: 1px; }
#tip .tip-row b { min-width: 52px; text-align: right; font-variant-numeric: tabular-nums; }
#tip .tip-row span { color: var(--ink2); }
.analysis h3:first-child { margin-top: 4px; }
.analysis ul, .analysis ol { margin: 6px 0; padding-left: 22px; max-width: 86ch; }
.analysis li { margin: 4px 0; }
nav { font-size: 13px; margin-top: 12px; display: flex; flex-wrap: wrap; gap: 4px 16px; }
a { color: var(--s1); }
</style>
</head>
<body>
<main>
<header>
<h1>RIKYU ビルドレポート — FormalizedFormalLogic/Foundation</h1>
<div class="muted">実行 <span class="mono">%RUN%</span></div>
<!--PUBLIC-->
<div class="badges">%BADGES%</div>
<div class="tiles">%TILES%</div>
<nav><a href="#analysis">分析</a><a href="#phases">フェーズ別リソース</a><a href="#timeline">時系列</a><a href="#build">ビルド</a><a href="#check">lake check</a><a href="#deps">依存取得</a><a href="#env">実行環境</a><a href="#logs">ログ</a></nav>
</header>

<section id="analysis" class="analysis"><h2>分析: 性能とボトルネック</h2>%ANALYSIS%</section>

<section id="phases"><h2>フェーズ別リソース</h2>
<p class="muted">CPU 時間はジョブの cgroup (cpu.stat) のフェーズ前後の差分。メモリ・I/O は 2 秒間隔のサンプルから集計 (短いフェーズは「–」)。
書き込み・読み出しはジョブのプロセスが write / read システムコールに渡したバイト数 (/proc/&lt;pid&gt;/io の wchar, rchar) の合計で、
「実際のストレージ読み」はページキャッシュに無くデバイスから読んだ分 (read_bytes) です。</p>
%PHASES%
<p class="muted">%GPU%</p>
</section>

<section id="timeline"><h2>時系列 (ジョブ全体)</h2>
<p class="muted">横軸はジョブ開始からの経過時間。背景の縞はフェーズの境界。グラフ上にポインタを置くと値を表示します (キーボードは ← →)。</p>
<div class="grid2">%OVERVIEW%</div>
</section>

%BUILD%
%CHECK%
%DEPS%

<section id="env"><h2>実行環境</h2>%ENV%</section>

<section id="logs"><h2>ログ</h2>
<p class="muted">各行の先頭の数値はフェーズ開始からの秒数。全文は同じディレクトリの <span class="mono">&lt;phase&gt;.log</span>、サンプルは <span class="mono">resmon.jsonl</span> にあります。</p>
%LOGS%</section>
</main>
<div id="tip" hidden></div>
<script type="application/json" id="data">%DATA%</script>
<script>
"use strict";
const D = JSON.parse(document.getElementById("data").textContent);
const tip = document.getElementById("tip");
const NS = "http://www.w3.org/2000/svg";
function el(tag, attrs, parent) {
  const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}
function placeTip(x, y) {
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  let left = x + 14, top = y + 14;
  if (left + r.width > innerWidth - 8) left = x - r.width - 14;
  if (top + r.height > innerHeight - 8) top = y - r.height - 14;
  tip.style.left = Math.max(8, left) + "px";
  tip.style.top = Math.max(8, top) + "px";
}
const pad = n => String(n).padStart(2, "0");
function fmtT(s, span) {
  if (span < 180) return (span < 20 ? s.toFixed(1) : Math.round(s)) + " 秒";
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), ss = Math.floor(s % 60);
  return h || span >= 7200 ? h + ":" + pad(m) + (span < 7200 ? ":" + pad(ss) : "") : m + ":" + pad(ss);
}
function timeStep(span) {
  for (const s of [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400]) if (span / s <= 8) return s;
  return 28800;
}
function niceMax(v) {
  if (!(v > 0)) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const k of [1, 1.5, 2, 3, 4, 5, 6, 8, 10]) if (k * p >= v) return k * p;
  return 10 * p;
}
const fmtV = v => v >= 100 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2);

function lineChart(host, c) {
  const W = 560, H = 210, L = 44, R = 12, T = 20, B = 24;
  const span = c.x1 - c.x0, n = c.t.length;
  let ymax = c.ref ? c.ref.y : 0;
  for (const s of c.series) for (const v of s.v) if (v > ymax) ymax = v;
  ymax = niceMax(ymax * 1.02);
  const X = t => L + (t - c.x0) / span * (W - L - R), Y = v => H - B - v / ymax * (H - T - B);
  if (c.series.length > 1) {
    const lg = document.createElement("div");
    lg.className = "legend";
    for (const s of c.series) {
      const sp = document.createElement("span");
      sp.style.setProperty("--c", "var(--" + s.color + ")");
      sp.textContent = s.name;
      lg.appendChild(sp);
    }
    host.appendChild(lg);
  }
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, tabindex: 0, role: "img", "aria-label": c.series.map(s => s.name).join("、") + " の時系列" });
  host.appendChild(svg);
  c.phases.forEach((p, i) => {
    const a = Math.max(p[1], c.x0), b = Math.min(p[2], c.x1);
    if (b <= a) return;
    if (i % 2) el("rect", { x: X(a), y: T, width: X(b) - X(a), height: H - T - B, fill: "var(--band)" }, svg);
    if (X(b) - X(a) > p[0].length * 11 + 6) { const t = el("text", { x: (X(a) + X(b)) / 2, y: 12, "text-anchor": "middle" }, svg); t.textContent = p[0]; }
  });
  for (let i = 0; i <= 4; i++) {
    const v = ymax * i / 4;
    el("line", { x1: L, x2: W - R, y1: Y(v), y2: Y(v), stroke: i ? "var(--grid)" : "var(--axis)", "stroke-width": 1 }, svg);
    el("text", { x: L - 6, y: Y(v) + 4, "text-anchor": "end" }, svg).textContent = fmtV(v).replace(/\.0+$/, "");
  }
  const step = timeStep(span);
  for (let t = Math.ceil(c.x0 / step) * step; t <= c.x1 + 1e-9; t += step) {
    el("line", { x1: X(t), x2: X(t), y1: H - B, y2: H - B + 4, stroke: "var(--axis)" }, svg);
    el("text", { x: X(t), y: H - 6, "text-anchor": "middle" }, svg).textContent = fmtT(t - (span < 180 ? c.x0 : 0), span);
  }
  if (c.ref) {
    el("line", { x1: L, x2: W - R, y1: Y(c.ref.y), y2: Y(c.ref.y), stroke: "var(--axis)", "stroke-width": 1 }, svg);
    el("text", { x: W - R - 2, y: Y(c.ref.y) - 4, "text-anchor": "end" }, svg).textContent = c.ref.label;
  }
  c.series.forEach((s, k) => {
    let d = "";
    for (let i = 0; i < n; i++) d += (i ? "L" : "M") + X(c.t[i]).toFixed(1) + " " + Y(s.v[i]).toFixed(1);
    if (k === 0) el("path", { d: d + `L${X(c.t[n - 1]).toFixed(1)} ${Y(0)}L${X(c.t[0]).toFixed(1)} ${Y(0)}Z`, fill: "var(--wash)" }, svg);
    el("path", { d, fill: "none", stroke: "var(--" + s.color + ")", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);
  });
  const cross = el("line", { y1: T, y2: H - B, stroke: "var(--ink2)", "stroke-width": 1, visibility: "hidden" }, svg);
  const dots = c.series.map(s => el("circle", { r: 4, fill: "var(--" + s.color + ")", stroke: "var(--surface)", "stroke-width": 2, visibility: "hidden" }, svg));
  let cur = -1;
  function show(i, cx, cy) {
    cur = i;
    const t = c.t[i];
    cross.setAttribute("x1", X(t)); cross.setAttribute("x2", X(t)); cross.setAttribute("visibility", "visible");
    tip.replaceChildren();
    const head = document.createElement("div");
    head.className = "tip-head";
    const ph = c.phases.find(p => t >= p[1] && t <= p[2]);
    head.textContent = fmtT(t - (span < 180 ? c.x0 : 0), Math.min(span, 7199)) + (span < 180 ? " (フェーズ内)" : "") + (ph ? " — " + ph[0] : "");
    tip.appendChild(head);
    c.series.forEach((s, k) => {
      dots[k].setAttribute("cx", X(t)); dots[k].setAttribute("cy", Y(s.v[i])); dots[k].setAttribute("visibility", "visible");
      const row = document.createElement("div");
      row.className = "tip-row";
      row.style.setProperty("--c", "var(--" + s.color + ")");
      const b = document.createElement("b"); b.textContent = fmtV(s.v[i]) + " " + c.unit;
      const sp = document.createElement("span"); sp.textContent = s.name;
      row.append(b, sp);
      tip.appendChild(row);
    });
    placeTip(cx, cy);
  }
  function hide() { cur = -1; tip.hidden = true; cross.setAttribute("visibility", "hidden"); dots.forEach(d => d.setAttribute("visibility", "hidden")); }
  svg.addEventListener("pointermove", e => {
    const r = svg.getBoundingClientRect();
    const t = c.x0 + ((e.clientX - r.left) / r.width * W - L) / (W - L - R) * span;
    let lo = 0, hi = n - 1;
    while (lo < hi) { const m = (lo + hi) >> 1; if (c.t[m] < t) lo = m + 1; else hi = m; }
    if (lo > 0 && t - c.t[lo - 1] < c.t[lo] - t) lo--;
    show(lo, e.clientX, e.clientY);
  });
  svg.addEventListener("pointerleave", hide);
  svg.addEventListener("blur", hide);
  svg.addEventListener("keydown", e => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    const i = Math.max(0, Math.min(n - 1, (cur < 0 ? 0 : cur) + (e.key === "ArrowRight" ? 1 : -1) * (e.shiftKey ? 10 : 1)));
    const r = svg.getBoundingClientRect();
    show(i, r.left + X(c.t[i]) / W * r.width, r.top + r.height / 3);
  });
}
document.querySelectorAll(".plot").forEach(h => lineChart(h, D.charts[h.dataset.chart]));
document.querySelectorAll("[data-tip]").forEach(row => {
  const show = e => { tip.replaceChildren(); tip.textContent = row.dataset.tip; const r = row.getBoundingClientRect(); placeTip(e.clientX || r.left + r.width / 2, e.clientY || r.bottom); };
  row.addEventListener("pointermove", show);
  row.addEventListener("focus", show);
  row.addEventListener("pointerleave", () => { tip.hidden = true; });
  row.addEventListener("blur", () => { tip.hidden = true; });
});
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
