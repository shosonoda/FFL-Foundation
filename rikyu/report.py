#!/usr/bin/env python3
"""Turn the logs of a RIKYU run into a self-contained HTML report (in Japanese).

Usage: report.py <run-dir> [repo-root] [--public <file>]

Reads what `rikyu.sh fetch` copied (phases.jsonl, resmon.jsonl, procs.jsonl, <phase>.log, sacct.txt)
and writes <run-dir>/report.html. The page has three tabs: the build report, the investigation of the checkers,
and the fix in Foundation. The text at the head of each is written by hand and kept in git, as
`rikyu/analysis/<run>.<tab>.<lang>.html` with <tab> one of build, checkers, fix and <lang> ja or en. The page carries every text in Japanese
and in English and switches between them in the browser. The repository is only read for the import graph.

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


def progress(log, t_start, anon):
    """What `--progress` of con-leche / con-ron tells: where the run stood when it ended, and the
    process memory at those moments. `log` is the phase log, `anon` the job's [(time, GiB)]."""
    def mem_at(t_rel):
        t = t_start + t_rel
        best = min(anon, key=lambda x: abs(x[0] - t), default=None)
        return best[1] if best and abs(best[0] - t) < 6 else None

    out = {}
    for line in log.splitlines():
        m = re.match(r"\[\s*([\d.]+)\] (?:con-leche|con-ron): (.*)", line)
        if not m:
            continue
        t, text = float(m.group(1)), m.group(2)
        if (x := re.match(r"parse done: (\d+) fold records", text)):
            out.update(records=int(x.group(1)), parse_t=t)
        elif (x := re.match(r"install done: .*?(\d+) checks pending", text)):
            out.update(install_t=t, install_mem=mem_at(t + 1), checks=int(x.group(1)))
        elif (x := re.match(r"install (\d+)/(\d+) ", text)):
            out.update(installed=int(x.group(1)))
        elif (x := re.match(r"check (\d+)/(\d+) (.*?) t=[\d.]+s", text)):  # con-ron names the kind before the name
            out.update(checked=int(x.group(1)), checks=int(x.group(2)), check_t=t, last=x.group(3).split()[-1])
        elif text.startswith("check done:"):
            out["complete"] = True
        elif (x := re.match(r"done: .*?(\d+) workers", text)):
            out["workers"] = int(x.group(1))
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
        commit = text("commit").strip()  # absent in runs made before the job recorded it: the report's own commit
        anon, threads = [], {}
        for l in text("resmon.jsonl").splitlines():
            if l.startswith("{"):
                try:
                    x = json.loads(l)
                except ValueError:
                    continue
                anon.append((x["t"], (x["cg"]["mem"].get("anon") or 0) / 2**30))
                threads[x["t"]] = max((r[3] for r in x["procs"]), default=0)
        for p in (json.loads(l) for l in text("phases.jsonl").splitlines() if l.startswith("{")):
            if p["phase"] in ("nodeinfo", "toolchain", "bwrap", "export-restore", "project") or p["phase"].startswith("export-d"):
                continue
            log = text(p["phase"] + ".log")
            # A run on the export of a few declarations: `<checker>-d<k>`, after the phase `export-d<k>`.
            sub = re.search(r"-d(\d+)$", p["phase"])
            narrowed = text(f"export-d{sub.group(1)}.log") if sub else ""
            decls = (re.search(r"\] declarations: (.*)", narrowed) or [0, ""])[1].split()
            size = re.search(r"depend on: (\S+), (\d+) lines", narrowed)
            caps = re.search(r"cap for this run: (\d+) GiB(?:, (\d+) s)?", log)
            t0 = p.get("t0") or float((re.search(r"# start ([\d.]+)", log) or [0, "0"])[1])
            cmd = re.search(r"\] \+ \S*/(\S+) (.*)", log)
            cfg = re.search(r"configuration: (\{.*\})", log)
            args = " ".join(a for a in (cmd.group(2).split() if cmd else []) if a.startswith("-") and a not in ("--silent", "--from-export", "--import"))
            if cfg:
                args = "num_threads=" + str(json.loads(cfg.group(1)).get("num_threads"))
            dog = re.search(r"watchdog: (time cap of (\d+) s|process memory (\d+) GiB)", log)
            rows.append({"run": name, "commit": commit, "checker": p["phase"], "bin": cmd.group(1) if cmd else p["phase"], "args": args,
                         "wall": p["t1"] - t0, "cpu": p.get("cpu_usec", 0) / 1e6 or None, "rc": p.get("rc"),
                         "peak": max((a for t, a in anon if t0 <= t <= p["t1"] + 2), default=None),
                         "threads": max((n for t, n in threads.items() if t0 <= t <= p["t1"] + 2), default=None),
                         "watchdog": "time" if dog and dog.group(2) else ("memory" if dog else None),
                         "alloc": meta.get("ncpu"), "host": meta.get("host", ""), "log": log, "t0": t0, "t1": p["t1"],
                         "progress": progress(log, t0, anon), "target": sub.group(1) if sub else "", "decls": decls,
                         "export": (size.group(1) + "B", int(size.group(2))) if size else None,
                         "cap_gb": caps.group(1) if caps else (dog.group(3) if dog and dog.group(3) else ""),
                         "cap_s": caps.group(2) if caps and caps.group(2) else ""})
    return rows


def other_checks(main_commit):
    """`lake check` phases of `build_check` runs made on other commits (the fix in Foundation):
    for each, the steps with their time, verdict and peak process memory."""
    out = []
    base = os.path.dirname(RUN)
    for name in sorted(os.listdir(base)):
        d = os.path.join(base, name)

        def text(f):
            try:
                with open(os.path.join(d, f), encoding="utf-8", errors="replace") as h:
                    return h.read()
            except OSError:
                return ""

        commit = text("commit").strip()
        log = text("check.log")
        if d == RUN or not name.endswith("-build_check") or not commit or commit == main_commit or not log:
            continue
        phases = [json.loads(l) for l in text("phases.jsonl").splitlines() if l.startswith("{")]
        c = next((p for p in phases if p.get("phase") == "check"), None)
        start = re.search(r"# start ([\d.]+)", log)
        if not c or not start:
            continue
        t0 = float(start.group(1))
        lines = [(float(m.group(1)), m.group(2)) for m in re.finditer(r"^\[\s*([\d.]+)\] (.*)$", log, re.M)]
        marks = [(t, x) for t, x in lines if re.match(r"Running .+ on solution", x)]
        verdict = {m.group(1): m.group(2) for _, x in lines if (m := re.match(r"(.+?) kernel (accepts|rejected) the solution", x))}
        anon = []
        for l in text("resmon.jsonl").splitlines():
            if l.startswith("{"):
                try:
                    x = json.loads(l)
                    anon.append((x["t"] - t0, (x["cg"]["mem"].get("anon") or 0) / 2**30))
                except ValueError:
                    pass
        end = c["t1"] - t0
        steps = [("export", 0.0, marks[0][0] if marks else end, None)]
        for i, (t, x) in enumerate(marks):
            name_ = re.sub(r"^Running (.+?) kernel on solution$", r"\1", x)
            steps.append((name_, t, marks[i + 1][0] if i + 1 < len(marks) else end, verdict.get(name_)))
        cmd = re.search(r"\+ lake check(.*)", log)
        out.append({"run": name, "commit": commit, "rc": c.get("rc"), "wall": end, "interrupted": "t0" not in c,
                    "cmd": ("lake check " + cmd.group(1).strip()).strip() if cmd else "lake check --paranoid",
                    "axioms": next((x for _, x in lines if x.startswith("Uses axioms")), ""),
                    "errors": [x for _, x in lines if x.startswith("error:") or "panicked" in x],
                    "steps": [{"name": n, "wall": b - a, "verdict": v, "peak": max((m for t, m in anon if a <= t <= b + 2), default=None)}
                              for n, a, b, v in steps], "log": log})
    return out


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


def T(ja, en):
    """Text in both languages; the page shows the one that is selected."""
    return f'<span lang="ja">{ja}</span><span lang="en">{en}</span>'


def J(ja, en):
    """The same pair as data for the charts, which are drawn in the browser."""
    return {"ja": ja, "en": en}


def TJ(x):
    return T(x["ja"], x["en"]) if isinstance(x, dict) else x


def dur(s, lang):
    if s is None:
        return "–"
    if s < 60:
        return f"{s:.1f} 秒" if lang == "ja" else f"{s:.1f} s"
    s = round(s)
    if s < 3600:
        return f"{s // 60} 分 {s % 60:02d} 秒" if lang == "ja" else f"{s // 60} min {s % 60:02d} s"
    return f"{s // 3600} 時間 {s % 3600 // 60:02d} 分" if lang == "ja" else f"{s // 3600} h {s % 3600 // 60:02d} min"


def fmt_dur(s):
    return "–" if s is None else T(dur(s, "ja"), dur(s, "en"))


def fmt_num(x, digits=1):
    return "–" if x is None else f"{x:,.{digits}f}"


def fmt_bytes_mb(mb):
    if mb is None:
        return "–"
    return f"{mb / 1000:,.1f} GB" if mb >= 1000 else f"{mb:,.0f} MB"


PHASES = {
    "nodeinfo": ("ノード情報の取得", "Node information"), "toolchain": ("ツールチェーンの展開", "Toolchain unpacked"),
    "bwrap": ("bubblewrap の準備", "bubblewrap set up"), "source": ("ソースの取得", "Source checked out"),
    "deps-fetch": ("依存の取得", "Dependencies fetched"), "deps-save": ("依存を tar で保存", "Dependencies saved as a tar"),
    "deps-restore": ("依存を tar から復元", "Dependencies restored"), "deps-verify": ("Mathlib の検証", "Mathlib verified"),
    "build": ("ビルド", "Build"), "build-noop": ("再ビルド (変更なし)", "Rebuild (nothing changed)"),
    "build-save": ("ビルド成果物を保存", "Build saved"), "build-restore": ("ビルド成果物を復元", "Build restored"),
    "export": ("エクスポートの保存", "Export saved"), "check": ("lake check --paranoid", "lake check --paranoid"),
    "sizes": ("サイズ集計", "Sizes"),
}


def phase_name(p):
    return PHASES.get(p, (p, p))


CHECKER_COMM = {"Lean default": "leanchecker", "Lean paranoid": "leanchecker-par", "lean4lean": "lean4lean",
                "nanoda": "nanoda_bin", "con-leche": "con-leche", "con-ron": "con-ron"}


def bars(rows, value):
    """rows: [(label html, value, tooltip ja, tooltip en, note)] -> a bar list; one series, so no legend."""
    top = max((r[1] for r in rows), default=0) or 1
    out = ['<div class="bars">']
    for label, v, tip_ja, tip_en, note in rows:
        out.append(
            f'<div class="bar-row" tabindex="0" data-tip-ja="{esc(tip_ja)}" data-tip-en="{esc(tip_en)}"><div class="bar-label">{label}</div>'
            f'<div class="bar-track"><div class="bar" style="width:{100 * v / top:.2f}%"></div></div>'
            f'<div class="bar-value">{value(v)}{" " + esc(note) if note else ""}</div></div>')
    out.append("</div>")
    return "".join(out)


def table(head, rows, num_from=1):
    out = ['<div class="table-wrap"><table><thead><tr>']
    out += [f'<th class="{"num" if i >= num_from else ""}">{h}</th>' for i, h in enumerate(head)]
    out.append("</tr></thead><tbody>")
    for r in rows:
        if len(r) == 1:  # a row that heads a group
            out.append(f'<tr class="group"><td colspan="{len(head)}">{r[0]}</td></tr>')
        else:
            out.append("<tr>" + "".join(f'<td class="{"num" if i >= num_from else ""}">{c}</td>' for i, c in enumerate(r)) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def log_block(title, text, limit=4000):
    lines = text.splitlines()
    total = len(lines)
    note = ""
    if total > limit:
        lines = lines[: limit // 4] + [f"… ({total - limit:,} lines omitted) …"] + lines[-(limit - limit // 4):]
        note = T("(一部のみ)", "(excerpt)")
    return (f'<details class="log"><summary>{title} <span class="muted">{T(f"{total:,} 行", f"{total:,} lines")} {note}</span></summary>'
            f'<pre>{esc(chr(10).join(lines))}</pre></details>')


def redact(page):
    """The page with what identifies the account removed: RIKYU user and project IDs, the numeric
    user and group IDs, and IPv4 addresses (the Lustre servers in `df`)."""
    ids = set(re.findall(r"(?:UserId|GroupId)=\w+\((\d+)\)", page)) | set(re.findall(r"\buid=(\d{4,})\b", page))
    page = re.sub(r"\brku\d{5}\b", "USER", page)
    page = re.sub(r"\brkp\d{5}\b", "PROJECT", page)
    for n in sorted(ids, key=len, reverse=True):
        page = re.sub(rf"\b{n}\b", "ID", page)
    page = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "IP", page)
    return page.replace("<!--PUBLIC-->", '<p class="muted">' + T(
        "公開用の版です。ログ中のアカウント名・課題 ID・数値 ID・IP アドレスは USER / PROJECT / ID / IP に置き換えています。",
        "This is the public copy: account names, project IDs, numeric IDs and IP addresses in the logs are replaced by USER, PROJECT, ID and IP.") + "</p>")


def runs_table(extra):
    """The table of checker runs, grouped by job and by the export they were given."""
    erows, group = [], None
    for r in extra:
        gp = {32: 1, 64: 2, 96: 3, 144: 4}.get(r["alloc"], 1)
        if (r["run"], r["target"]) != group:
            group = (r["run"], r["target"])
            n = len(r["decls"])
            if not n:
                what = T("エクスポート全体", "the whole export")
            elif n == 1:
                what = T("次の宣言とその依存だけのエクスポート", "the export of this declaration and what it depends on") + f': <span class="mono">{esc(r["decls"][0])}</span>'
            else:
                what = (T(f"次の {n} 宣言とその依存だけのエクスポート", f"the export of these {n} declarations and what they depend on")
                        + f': <span class="mono">{esc(", ".join(d.replace("FFL.", "", 1) for d in r["decls"]))}</span>')
            size = " (" + T(f'{esc(r["export"][0])}、{r["export"][1]:,} 行', f'{esc(r["export"][0])}, {r["export"][1]:,} lines') + ")" if r["export"] else ""
            commit = f' — {T("コミット", "commit")} <span class="mono">{esc(r["commit"][:8])}</span>' if r["commit"] else ""
            erows.append([f'{T("ジョブ", "Job")} <span class="mono">{esc(r["run"])}</span>{commit} — {r["alloc"]} {T("コア", "cores")}, {gp * 400} GB — {what}{size}'])
        if r["rc"] == 0:
            res = f'<span class="ok">✓ {T("合格", "accepted")}</span>'
        elif r["watchdog"] == "memory":
            res = f'<span class="bad">✗ {T(f"メモリ {r['cap_gb']} GiB で打ち切り", f"stopped at {r['cap_gb']} GiB of memory")}</span>'
        elif r["watchdog"] == "time":
            res = T(f"未完了 ({r['cap_s']} 秒で打ち切り)", f"unfinished (stopped after {r['cap_s']} s)")
        elif r["rc"] is None:
            res = f'<span class="bad">✗ {T("ジョブの時間切れ", "the job ran out of time")}</span>'
        elif "overflowed its stack" in r["log"]:
            res = f'<span class="bad">✗ {T("スタックオーバーフローで異常終了", "aborted on a stack overflow")}</span>'
        else:
            res = f'<span class="bad">✗ {T("終了コード", "exit code")} {r["rc"]}</span>'
        g = r["progress"]
        if g.get("checks"):
            done = g["checks"] if g.get("complete") else g.get("checked", 0)
            prog = f'{done:,} / {g["checks"]:,}'
            inst = f'{g["install_t"]:.0f} s / {fmt_num(g.get("install_mem"))} GiB' if "install_t" in g else "–"
        elif g.get("records"):
            prog, inst = "–", T(f'未完了 ({g.get("installed", 0):,} / {g["records"]:,})', f'unfinished ({g.get("installed", 0):,} / {g["records"]:,})')
        else:
            prog = inst = "–"
        erows.append([f'{esc(r["bin"])} <span class="mono muted">{esc(r["args"])}</span>', fmt_dur(r["wall"]),
                      fmt_num(r["cpu"] / r["wall"]) if r["cpu"] else "–", str(r["threads"] or "–"), inst, prog,
                      fmt_num(r["peak"]), res])
    return table([T("チェッカーと引数", "Checker and arguments"), T("経過時間", "Elapsed"), T("平均<br>コア数", "Cores on<br>average"),
                  T("スレッド数<br>(最大)", "Threads<br>(peak)"), T("install 完了<br>(時刻 / メモリ)", "Install done<br>(time / memory)"),
                  T("済んだ検査<br>(終了時)", "Checks done<br>(at the end)"), T("プロセスメモリ<br>最大 [GiB]", "Process memory,<br>peak [GiB]"), T("結果", "Result")], erows)


def runs_logs(extra):
    out = ""
    for r in extra:
        what = f'{esc(r["bin"])} {esc(r["args"])}' + (f' — {esc(", ".join(d.replace("FFL.", "", 1) for d in r["decls"]))[:90]}' if r["decls"] else "")
        out += log_block(f'<span class="mono">{what}</span> ' + T(f'(ジョブ {esc(r["run"])} の {esc(r["checker"])}.log)', f'({esc(r["checker"])}.log of job {esc(r["run"])})'), r["log"], limit=160)
    return out


RUNS_INTRO = T(
    '保存したエクスポート、またはその一部に対して、チェッカーを 1 つずつ Lake と同じ形のサンドボックス内で直接実行したもの (<span class="mono">rikyu/checkers.sbatch</span>)。'
    '時間またはプロセスメモリが上限に達したら打ち切ります。con-leche と con-ron は、全レコードを 1 スレッドで読み込む install 段階のあと、記録した検査を複数ワーカーで実行する check 段階に入ります。'
    '「install 完了」はその時刻とその時のメモリ、「済んだ検査」は終了時点の数です。',
    'Each checker run directly, one at a time, on the saved export or on a part of it, inside a sandbox of the shape Lake uses (<span class="mono">rikyu/checkers.sbatch</span>). '
    'A run is stopped when it reaches a cap on time or on process memory. con-leche and con-ron first install every record on one thread, then run the recorded checks on several workers. '
    '"Install done" gives the time and the memory at that moment; "checks done" is the count when the run ended.')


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
    m = re.search(r"\+ lake check(.*)", read("check.log"))
    check_cmd = ("lake check " + m.group(1).strip()).strip() if m else "lake check --paranoid"
    PHASES["check"] = (check_cmd, check_cmd)
    charts = {}
    bands = [[J(*phase_name(p["phase"])), round(p["t0"] - t0, 2), round(p["t1"] - t0, 2)] for p in phases]

    def add_charts(prefix, lo, hi, which):
        b = bucket(rates, lo, hi, t0)
        if not b:
            return ""
        x0, x1 = round(lo - t0, 2), round(hi - t0, 2)
        spec = {
            "cpu": (J("CPU 使用コア数", "CPU cores in use"), J("コア", "cores"),
                    [(J("合計 (ユーザー + カーネル)", "total (user + kernel)"), "s1", "cores"), (J("うちカーネル (sys)", "of which kernel (sys)"), "s2", "sys")],
                    {"y": ncpu, "label": J(f"割当 {ncpu} コア", f"{ncpu} cores allocated")}),
            "lean": (J("同時に動いている lean プロセス数", "lean processes running at once"), J("個", "processes"),
                     [(J("lean プロセス", "lean processes"), "s1", "nlean")], None),
            "mem": (J("メモリ (ジョブの cgroup)", "Memory (the job's cgroup)"), "GiB",
                    [(J("プロセスのメモリ (anon)", "process memory (anon)"), "s1", "anon"), (J("ページキャッシュ (file)", "page cache (file)"), "s2", "file")], None),
            "io": (J("ファイル I/O (ジョブのプロセス合計)", "File I/O (all processes of the job)"), "MB/s",
                   [(J("書き込み (write)", "written (write)"), "s1", "wr"), (J("読み出し (read)", "read (read)"), "s2", "rc"),
                    (J("うちストレージから実際に読んだ分", "of which actually read from storage"), "s3", "rd")], None),
            "net": (J("ネットワーク受信 (ノード全体)", "Network received (whole node)"), "MB/s", [(J("受信", "received"), "s1", "rx")], None),
            "psi": (J("待ち時間の割合 (PSI some)", "Share of time stalled (PSI some)"), "%",
                    [(J("CPU 待ち", "waiting for CPU"), "s1", "psi_cpu"), (J("I/O 待ち", "waiting for I/O"), "s2", "psi_io")], None),
        }
        out = []
        for w in which:
            title, unit, series, ref = spec[w]
            key = f"{prefix}-{w}"
            charts[key] = {"x0": x0, "x1": x1, "t": b["t"], "unit": unit, "ref": ref, "phases": bands,
                           "series": [{"name": n, "color": c, "v": b[k]} for n, c, k in series]}
            out.append(f'<figure class="chart"><figcaption>{TJ(title)} <span class="muted">[{TJ(unit)}]</span></figcaption><div class="plot" data-chart="{key}"></div></figure>')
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
        ok = "✓" if p["rc"] == 0 else (T("中断", "cut short") if p["rc"] is None else f"✗ ({p['rc']})")
        phase_rows.append([
            f'<div class="nowrap">{T(*map(esc, phase_name(p["phase"])))}</div><div class="muted mono">{esc(p["phase"])}</div>',
            f'<div class="cellbar"><span style="width:{100 * wall / max_wall:.1f}%"></span></div>{fmt_dur(wall)}',
            fmt_num(cpu), fmt_num(st["avg"]), f'{st["sys"]:.0f}%',
            fmt_num(st["anon"]), fmt_num(st["mem"]), fmt_bytes_mb(st["wr"]), fmt_bytes_mb(st["rc"]), fmt_bytes_mb(st["rd"]),
            ok])
    phase_table = table([
        T("フェーズ", "Phase"), T("経過時間", "Elapsed"), T("CPU 時間 [秒]", "CPU time [s]"),
        T(f"平均コア数<br>(割当 {ncpu})", f"Cores on average<br>(of {ncpu})"), T("うちカーネル<br>時間", "of which<br>kernel time"),
        T("プロセス<br>メモリ最大 [GiB]", "Process memory,<br>peak [GiB]"), T("cgroup<br>メモリ最大 [GiB]", "cgroup memory,<br>peak [GiB]"),
        T("書き込み<br>(write)", "Written<br>(write)"), T("読み出し<br>(read)", "Read<br>(read)"),
        T("うち実際の<br>ストレージ読み", "of which read<br>from storage"), T("結果", "Result")], phase_rows)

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
        dur_of = {m: j["dur"] for m, j in mods.items()}
        deps = import_graph(set(dur_of))
        path, crit, simulate = schedule(dur_of, deps)
        wall = b["t1"] - b["t0"]
        noop = by_name.get("build-noop")
        overhead = (noop["t1"] - noop["t0"]) if noop else 0.0
        total = sum(dur_of.values())
        cpu_known = [j for j in mods.values() if "cpu" in j]
        facts = {"modules": len(mods), "jobs": len(jobs), "sum": total, "crit": crit, "wall": wall, "overhead": overhead,
                 "warn": sum(j["mark"] == "⚠" for j in jobs), "cpu": b["cpu_usec"] / 1e6}
        on_path = set(path)
        top = sorted(mods.values(), key=lambda j: -j["dur"])[:25]
        rows = []
        for j in top:
            ja = f'{j["name"]}\nLake 計測 {j["dur"]:.1f} 秒'
            en = f'{j["name"]}\n{j["dur"]:.1f} s as measured by Lake'
            if "cpu" in j:
                ja += f'\nCPU {j["cpu"]:.1f} 秒 / 最大 RSS {j["rss"]:.1f} GiB / {j["thr"]} スレッド'
                en += f'\nCPU {j["cpu"]:.1f} s / peak RSS {j["rss"]:.1f} GiB / {j["thr"]} threads'
            if j["name"] in on_path:
                ja, en = ja + "\nクリティカルパス上", en + "\non the critical path"
            rows.append((esc(j["name"].replace("Foundation.", "", 1)), j["dur"], ja, en, "◆" if j["name"] in on_path else ""))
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
                yen = f'{r["wall"] * gp * YEN_PER_GPU_HOUR / 3600:,.0f}'
                sim_rows.append([f"{p}", fmt_dur(est),
                                 f'<div class="cellbar"><span style="width:{100 * r["wall"] / slowest:.1f}%"></span></div>{fmt_dur(r["wall"])}',
                                 fmt_num(r["cpu"], 0), fmt_num(r["cpu"] / r["wall"]), T(f"{yen} 円", f"{yen} yen"),
                                 T(f'{esc(r["host"])} / 割当 {r["alloc"]} コア (GPU {gp})', f'{esc(r["host"])} / {r["alloc"]} cores allocated ({gp} GPU)')
                                 + (T(" ← このレポートのジョブ", " ← the job of this report") if r["main"] else "")])
        path_rows = [[esc(m), fmt_num(dur_of[m]), fmt_num(mods[m].get("cpu")), fmt_num(mods[m].get("rss"))] for m in path if dur_of[m] >= 1.0]
        heavy = sorted(cpu_known, key=lambda j: -j.get("rss", 0))[:1]
        cpu_s, avg, share = b["cpu_usec"] / 1e6, b["cpu_usec"] / 1e6 / wall, 100 * b["cpu_usec"] / 1e6 / wall / ncpu
        lead_ja = (f'Mathlib はキャッシュから取得し、Foundation の <strong>{len(mods):,}</strong> モジュールをソースからビルドしました。'
                   f'経過時間 <strong>{dur(wall, "ja")}</strong>、CPU 時間 {cpu_s:,.0f} 秒 (平均 {avg:.1f} コア、{ncpu} コア中 {share:.0f}%)。'
                   f'モジュールごとの Lake 計測時間の合計は {dur(total, "ja")}、import グラフ上の最長経路 (クリティカルパス) は <strong>{dur(crit, "ja")}</strong> です。')
        lead_en = (f'Mathlib came from its cache; the <strong>{len(mods):,}</strong> modules of Foundation were built from source in '
                   f'<strong>{dur(wall, "en")}</strong>, using {cpu_s:,.0f} s of CPU time ({avg:.1f} cores on average, {share:.0f}% of the {ncpu} allocated). '
                   f'The build times Lake reports for the modules add up to {dur(total, "en")}, and the longest chain of imports (the critical path) takes <strong>{dur(crit, "en")}</strong>.')
        est_ja = (f'「見積り」は、このジョブで実測したモジュール別時間と import グラフから、残りの経路が長いモジュールを優先するスケジューラで p コアを使った場合のビルド時間を計算したもの'
                  f'(1 モジュール 1 コアと仮定し、Lake の起動・トレース確認の固定時間 {overhead:.1f} 秒を加算)。クリティカルパスより短くはなりません。'
                  f'「実測」は同じコミットを別ジョブでビルドした結果で、32 コア未満は 1 GPU の割当の中で <span class="mono">taskset</span> と <span class="mono">LEAN_NUM_THREADS</span> によりコア数を制限しています。'
                  f'費用はビルド時間 × GPU 数 × {YEN_PER_GPU_HOUR} 円/時。')
        est_en = (f'The estimate schedules the module times measured in this job on p cores along the import graph, taking the module with the longest remaining chain first '
                  f'(one core per module, plus the {overhead:.1f} s Lake needs to start and check its traces). It cannot go below the critical path. '
                  f'The measurements are builds of the same commit in other jobs; below 32 cores they are restricted, inside a 1-GPU allocation, with <span class="mono">taskset</span> and <span class="mono">LEAN_NUM_THREADS</span>. '
                  f'Cost is build time × GPUs × {YEN_PER_GPU_HOUR} yen per hour.')
        build_html = f"""
<section id="build"><h2>{T("ビルドの詳細", "The build")}</h2>
<p class="lead">{T(lead_ja, lead_en)}</p>
<div class="grid2">{add_charts("build", b["t0"], b["t1"], ("cpu", "lean", "mem", "psi"))}</div>
<h3>{T("時間のかかったモジュール (上位 25)", "The 25 slowest modules")}</h3>
<p class="muted">{T("Lake が報告した各モジュールのビルド時間。◆ はクリティカルパス上のモジュール。", "Build time of each module as Lake reports it. ◆ marks modules on the critical path.")}</p>
{bars(rows, lambda v: T(f"{v:,.1f} 秒", f"{v:,.1f} s"))}
<h3>{T("コア数とビルド時間", "Cores and build time")}</h3>
<p class="muted">{T(est_ja, est_en)}</p>
{table([T("コア数", "Cores"), T("見積り", "Estimate"), T("実測ビルド時間", "Measured build time"), T("CPU 時間 [秒]", "CPU time [s]"), T("平均コア数", "Cores on average"), T("ビルド分の費用", "Cost of the build"), T("ノード / 割当", "Node / allocation")], sim_rows)}
<details class="log"><summary>{T("クリティカルパスのモジュール一覧", "Modules on the critical path")} <span class="muted">{T(f"全 {len(path)} モジュールのうち 1 秒以上の {len(path_rows)} 個、import の順", f"the {len(path_rows)} of {len(path)} that take a second or more, in import order")}</span></summary>
{table([T("モジュール", "Module"), T("Lake 計測 [秒]", "Lake [s]"), "CPU [s]", T("最大 RSS [GiB]", "Peak RSS [GiB]")], path_rows)}</details>
</section>"""
        facts["sim"] = {p: simulate(p) + overhead for p in (1, 8, 16, 32, 64, 144)}
        facts["path"] = path
        facts["max_rss"] = heavy[0]["rss"] if heavy else None

    # ---- check
    related = related_runs()
    main_commit = next((x.split()[0] for _, x in log_lines("source") if re.match(r"[0-9a-f]{40} ", x)), "")
    extra = checker_runs()
    for r in extra:
        r["commit"] = r["commit"] or main_commit
    base_runs = [r for r in extra if r["commit"] == main_commit]
    fix_runs = [r for r in extra if r["commit"] != main_commit]
    check_html = ""
    c = by_name.get("check")
    c_end = c["t1"] if c else (t_end if running and read("phase").strip() == "check" else None)
    lines = log_lines("check")
    if lines and c_end:
        c_t0 = c["t0"] if c else float(re.search(r"# start ([\d.]+)", read("check.log")).group(1))
        marks = [(t, x) for t, x in lines if re.match(r"Running .+ on solution", x)]
        cprocs = [p for p in procs if c_t0 - 3 <= p["first"] <= c_end + 3]
        # Lake's own two messages reach the log late (its stdout is a pipe, flushed with the next one), so
        # the first two steps are timed by the sandboxed `lake check` process that builds and exports.
        exporter = next((p for p in cprocs if p["comm"] == "lake" and p["cmd"].endswith("/lake check")), None)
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
        steps = {"Resolving dependencies": ("依存の解決 (lake resolve-deps)", "Resolving dependencies (lake resolve-deps)"),
                 "Building and exporting": ("ビルド確認とエクスポート", "Checking the build and exporting"),
                 "Resolving dependencies and exporting": ("依存の解決・ビルド確認・エクスポート", "Resolving dependencies, checking the build, exporting")}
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
            ja, en = steps.get(x, (name, name))
            if name not in CHECKER_COMM:
                res = ""
            elif v == "accepts":
                res = f'<span class="ok">✓ {T("合格", "accepted")}</span>'
            elif v == "rejected":
                res = f'<span class="bad">✗ {T("失敗", "failed")}</span>'
            else:
                res = T("実行中", "running") if running else T("中断 (判定なし)", "cut short (no verdict)")
            rows.append([T(esc(ja), esc(en)), fmt_dur(end - t), fmt_num(cpu), fmt_num(cpu / (end - t), 1) if cpu and end > t else "–",
                         fmt_num(rss / 2**20 if rss else None), str(thr or "–"), res])
            tip_ja, tip_en = f'{ja}\n{dur(end - t, "ja")}', f'{en}\n{dur(end - t, "en")}'
            if cpu:
                tip_ja += f"\nCPU {cpu:.0f} 秒 / 最大 RSS {rss / 2**20:.1f} GiB"
                tip_en += f"\nCPU {cpu:.0f} s / peak RSS {rss / 2**20:.1f} GiB"
            bar_rows.append((T(esc(ja), esc(en)), end - t, tip_ja, tip_en, "✗" if v == "rejected" else ""))
        facts["check"] = {"verdict": verdict, "errors": errors, "wall": c_end - c_t0}
        axioms = next((x for _, x in lines if x.startswith("Uses axioms")), "")
        plain = related.get("plain")
        plain_html = ""
        if plain:
            ok = plain["rc"] == 0
            res = f'<span class="ok">✓ {T("合格 (終了コード 0)", "accepted (exit code 0)")}</span>' if ok else f'<span class="bad">✗ {T("終了コード", "exit code")} {plain["rc"]}</span>'
            plain_html = f"""
<h3>{T('参考: <span class="mono">--paranoid</span> なしの <span class="mono">lake check</span>', 'For reference: <span class="mono">lake check</span> without <span class="mono">--paranoid</span>')}</h3>
<p>{T(f'別ジョブ (<span class="mono">{esc(plain["run"])}</span>) で、保存済みのビルドを復元して Lean 本体のカーネルだけで検査した結果:', f'In another job (<span class="mono">{esc(plain["run"])}</span>), which restored the saved build and ran Lean\'s own kernel alone:')}
{res}{T("、経過時間 ", ", in ")}{fmt_dur(plain["wall"])}{T("。", ".")}
<span class="mono">{esc(plain["axioms"])}</span></p>"""
        check_html = f"""
<section id="check"><h2><span class="mono">{esc(check_cmd)}</span> {T("の詳細", "in detail")}</h2>
<p class="lead">{T("サンドボックス (bubblewrap) 内で依存解決・ビルド・エクスポートを行い、エクスポートを各チェッカーで順番に検査します。チェッカーは 1 つずつ順に実行されます。下の表の CPU・メモリは 2 秒間隔のサンプルによる値です。",
                    "Inside a sandbox (bubblewrap), Lake resolves the dependencies, builds, and exports; the checkers then go over the export one after another. CPU and memory in the table come from samples taken every 2 s.")}</p>
{bars(bar_rows, fmt_dur)}
{table([T("ステップ", "Step"), T("経過時間", "Elapsed"), T("CPU 時間 [秒]", "CPU time [s]"), T("平均コア数", "Cores on average"), T("最大 RSS [GiB]", "Peak RSS [GiB]"), T("スレッド数 (最大)", "Threads (peak)"), T("判定", "Verdict")], rows)}
{"<p>" + esc(axioms) + "</p>" if axioms else ""}
{"".join(f'<p class="bad">{esc(e)}</p>' for e in errors)}
{plain_html}
<div class="grid2">{add_charts("check", c_t0, c_end, ("cpu", "mem", "io", "psi"))}</div>
</section>"""

    # ---- dependencies
    deps_html = ""
    d = by_name.get("deps-fetch")
    if d:
        deps_html = f"""
<section id="deps"><h2>{T("依存取得の詳細", "Fetching the dependencies")}</h2>
<p class="lead">{T(f'<span class="mono">lake exe cache get</span> は依存パッケージの git clone、<span class="mono">cache</span> 実行ファイルのビルド、Mathlib キャッシュのダウンロードと展開を行います ({dur(d["t1"] - d["t0"], "ja")})。',
                    f'<span class="mono">lake exe cache get</span> clones the dependencies with git, builds the <span class="mono">cache</span> executable, and downloads and unpacks Mathlib\'s cache ({dur(d["t1"] - d["t0"], "en")}).')}</p>
<div class="grid2">{add_charts("deps", d["t0"], d["t1"], ("cpu", "net", "io", "mem"))}</div></section>"""

    # ---- overview
    overview = add_charts("all", t0, t_end, ("cpu", "mem", "io", "net"))

    # ---- sacct, cost, environment
    sacct = [l.split("|") for l in read("sacct.txt").splitlines() if "|" in l]
    acct = dict(zip(sacct[0], sacct[1])) if len(sacct) > 1 else {}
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
    model, mem_gib, page = esc(grab(r"Model name:\s*(.+)")), esc(grab(r"Mem:\s+(\d+)")), esc(grab(r"== page size\]?\s*\n\[[^\]]*\] (\d+)"))
    cpus = meta.get("cpus", ["?"])
    alloc_mem = esc(re.search(r"mem=(\w+)", acct.get("AllocTRES", "mem=?")).group(1))
    env_rows = [
        [T("ジョブ", "Job"), f'{esc(acct.get("JobID", read("jobid").strip()))} ({esc(acct.get("JobName", ""))}) — {esc(acct.get("State", "RUNNING" if running else ""))}'],
        [T("ノード", "Node"), f'{esc(meta.get("host", ""))}: {model}, ' + T(f'{meta.get("node_cpus", "")} コア, メモリ {mem_gib} GiB, ページサイズ {page} バイト', f'{meta.get("node_cpus", "")} cores, {mem_gib} GiB of memory, page size {page} bytes')],
        [T("割当", "Allocation"), T(f"GPU {gpus} 基 / {ncpu} コア (CPU {cpus[0]}–{cpus[-1]}) / メモリ {alloc_mem}", f"{gpus} GPU / {ncpu} cores (CPUs {cpus[0]}–{cpus[-1]}) / {alloc_mem} of memory")],
        [T("OS / カーネル", "OS / kernel"), esc(grab(r"\] (Linux \S+ \S+)"))],
        [T("作業場所", "Where the work is done"), T("計算ノードのスクラッチ <span class='mono'>/tmp</span> (NVMe, xfs)。ログとキャッシュ tar はグループ領域 <span class='mono'>/data1</span> (Lustre, HDD)",
                                             "Scratch on the compute node, <span class='mono'>/tmp</span> (NVMe, xfs). Logs and cache tars are on group storage, <span class='mono'>/data1</span> (Lustre, HDD)")],
        [T("ツールチェーン", "Toolchain"), esc(next((x for _, x in log_lines("toolchain") if x.startswith("Lean (version")), "–"))],
        [T("ソース", "Source"), esc(next((x for _, x in log_lines("source") if re.match(r"[0-9a-f]{40} ", x)), "–"))],
        [T("期間", "Period"), f'{esc(acct.get("Start", ""))} → {esc(acct.get("End", ""))}'],
    ]

    # ---- verdicts and tiles
    ck = facts.get("check", {})
    build_ok = b is not None and b["rc"] == 0
    check_rc = c["rc"] if c else None
    n_ok = sum(v == "accepts" for v in ck.get("verdict", {}).values())
    n_all = len(ck.get("verdict", {}))
    cmd_html = f'<span class="mono">{esc(check_cmd)}</span>'
    if check_rc == 0:
        check_badge = f'<span class="badge ok">✓ {cmd_html}: {T("合格", "passes")}</span>'
    elif check_rc is None and n_ok == n_all:
        check_badge = f'<span class="badge warn">… {cmd_html}: {T("未完了", "not finished")}</span>'
    else:
        rest_ja, rest_en = ("、残りはジョブ中断で未実行", "; the rest did not run before the job was stopped") if check_rc is None else ("", "")
        check_badge = (f'<span class="badge bad">✗ {cmd_html}: '
                       + T(f"不合格 (判定の出たチェッカー {n_all} 個中 {n_ok} 個が合格{rest_ja})", f"does not pass ({n_ok} of the {n_all} checkers that reached a verdict accepted{rest_en})") + "</span>")
    if related.get("plain"):
        ok = related["plain"]["rc"] == 0
        check_badge += (f'<span class="badge {"ok" if ok else "bad"}">{"✓" if ok else "✗"} <span class="mono">lake check</span> '
                        + T(f'(--paranoid なし、別ジョブ): {"合格" if ok else "不合格"}', f'(without --paranoid, another job): {"passes" if ok else "does not pass"}') + "</span>")
    build_badge = (f'<span class="badge ok">✓ {T("ビルド: 成功", "Build: succeeded")}</span>' if build_ok
                   else f'<span class="badge bad">✗ {T("ビルド: 失敗または未実行", "Build: failed or not run")}</span>')
    tiles = [
        (T("ジョブ全体", "The whole job"), fmt_dur(elapsed), T(f"GPU {gpus} 基 × {elapsed / 3600:.2f} 時間", f"{gpus} GPU × {elapsed / 3600:.2f} h")),
        (T("Foundation のビルド", "Building Foundation"), fmt_dur(facts["wall"]) if facts.get("wall") else "–",
         T(f'{facts.get("modules", 0):,} モジュール / 平均 {facts["cpu"] / facts["wall"]:.1f} コア', f'{facts.get("modules", 0):,} modules / {facts["cpu"] / facts["wall"]:.1f} cores on average') if facts.get("wall") else ""),
        (cmd_html, fmt_dur(ck["wall"]) if ck.get("wall") else "–",
         T(f"判定の出た {n_all} チェッカー中 {n_ok} 個合格", f"{n_ok} of the {n_all} checkers with a verdict accepted") if n_all else ""),
        (T("メモリ最大", "Peak memory"), f"{peak_anon:.0f} GiB", T(f"ページキャッシュ込み {peak_mem:.0f} GiB / 割当 {gpus * 400} GB", f"{peak_mem:.0f} GiB with page cache / {gpus * 400} GB allocated")),
        (T("CPU 時間 [コア時間]", "CPU time [core-hours]"), f"{total_cpu / 3600:.2f}",
         T(f"割当 {ncpu * elapsed / 3600:.1f} コア時間の {100 * total_cpu / (ncpu * elapsed):.0f}%", f"{100 * total_cpu / (ncpu * elapsed):.0f}% of the {ncpu * elapsed / 3600:.1f} core-hours allocated")),
        (T("費用 (概算)", "Cost (approx.)"), T(f"{cost:,.0f} 円", f"{cost:,.0f} yen"), T(f"{YEN_PER_GPU_HOUR} 円 / GPU 時間", f"{YEN_PER_GPU_HOUR} yen per GPU-hour")),
    ]
    tiles_html = "".join(f'<div class="tile"><div class="tile-label">{l}</div><div class="tile-value">{v}</div><div class="tile-sub">{s}</div></div>' for l, v, s in tiles)

    gpu = [s["gpu"] for s in samples if s.get("gpu")]
    gpu_util = max((float(g[0][1]) for g in gpu if g and g[0][1].replace(".", "").isdigit()), default=None)
    logs = "".join(log_block(f'<span class="mono">{esc(p["phase"])}.log</span> — {T(*map(esc, phase_name(p["phase"])))}', read(p["phase"] + ".log")) for p in phases)
    logs += log_block('<span class="mono">job.log</span>', read("job.log")) + log_block('<span class="mono">sacct.txt</span>', read("sacct.txt"))
    if related.get("diag"):
        run = esc(related["diag"]["run"])
        logs += log_block(T(f"leanchecker-paranoid の診断 (別ジョブ {run} の evidence.log)", f"Diagnosis of leanchecker-paranoid (evidence.log of job {run})"), related["diag"]["log"])
    if related.get("plain"):
        run = esc(related["plain"]["run"])
        logs += log_block(T(f"--paranoid なしの lake check (別ジョブ {run} の check.log)", f"lake check without --paranoid (check.log of job {run})"), related["plain"]["log"])
    def written(tab):
        def one(lang):
            try:
                with open(os.path.join(ROOT, "rikyu", "analysis", f"{os.path.basename(RUN)}.{tab}.{lang}.html"), encoding="utf-8") as f:
                    return f.read()
            except OSError:
                return ""

        ja, en = one("ja"), one("en")
        return (f'<div lang="ja">{ja}</div><div lang="en">{en or ja}</div>' if ja or en
                else f'<p class="muted">{T("(未記入です)", "(nothing written yet)")}</p>')

    def checks_section(checks):
        out = ""
        for k in checks:
            rows = []
            for st in k["steps"]:
                if st["name"] == "export":
                    label, res = T("依存の解決・ビルド確認・エクスポート", "Resolving dependencies, checking the build, exporting"), ""
                else:
                    label = esc(st["name"])
                    res = (f'<span class="ok">✓ {T("合格", "accepted")}</span>' if st["verdict"] == "accepts"
                           else f'<span class="bad">✗ {T("失敗", "failed")}</span>' if st["verdict"] == "rejected"
                           else T("判定なし", "no verdict"))
                rows.append([label, fmt_dur(st["wall"]), fmt_num(st["peak"]), res])
            n_ok = sum(st["verdict"] == "accepts" for st in k["steps"])
            n_all = sum(st["name"] != "export" for st in k["steps"])
            state = (f'<span class="ok">✓ {T("終了コード 0", "exit code 0")}</span>' if k["rc"] == 0
                     else T("中断", "cut short") if k["interrupted"]
                     else f'<span class="bad">✗ {T("終了コード", "exit code")} {k["rc"]}</span>')
            out += (f'<section><h2><span class="mono">{esc(k["cmd"])}</span> — {T("コミット", "commit")} <span class="mono">{esc(k["commit"][:8])}</span></h2>'
                    f'<p>{T("ジョブ", "Job")} <span class="mono">{esc(k["run"])}</span>: {state}{T("、", ", ")}'
                    f'{T(f"チェッカー {n_all} 個中 {n_ok} 個が合格、経過時間 ", f"{n_ok} of {n_all} checkers accepted, in ")}{fmt_dur(k["wall"])}{T("。", ".")}'
                    f' <span class="mono">{esc(k["axioms"])}</span></p>'
                    + "".join(f'<p class="bad mono">{esc(e)}</p>' for e in k["errors"][:6])
                    + table([T("ステップ", "Step"), T("経過時間", "Elapsed"), T("プロセスメモリ最大 [GiB]", "Process memory, peak [GiB]"), T("判定", "Verdict")], rows)
                    + log_block(f'<span class="mono">check.log</span> ' + T(f'(ジョブ {esc(k["run"])})', f'(job {esc(k["run"])})'), k["log"], limit=300)
                    + "</section>")
        return out

    def runs_section(rows, ident):
        if not rows:
            return ""
        return (f'<section id="{ident}"><h2>{T("測定の一覧", "The runs")}</h2><p class="muted">{RUNS_INTRO}</p>{runs_table(rows)}</section>'
                f'<section><h2>{T("ログ", "Logs")}</h2><p class="muted">{T("長いログは先頭と末尾だけを載せています。", "Long logs are shown as their beginning and end only.")}</p>{runs_logs(rows)}</section>')

    with open(os.path.join(RUN, "facts.json"), "w") as f:
        json.dump({"phases": phase_stats, "build": {k: v for k, v in facts.items() if k != "check"}, "check": ck, "elapsed": elapsed,
                   "cost": cost, "peak_mem": peak_mem, "peak_anon": peak_anon, "gpu_util_max": gpu_util}, f, ensure_ascii=False, indent=1, default=str)

    page = TEMPLATE
    for key, val in {
        "%RUN%": esc(os.path.basename(RUN)), "%BADGES%": build_badge + check_badge, "%TILES%": tiles_html,
        "%ANALYSIS_BUILD%": written("build"), "%ANALYSIS_CHECKERS%": written("checkers"), "%ANALYSIS_FIX%": written("fix"),
        "%CHECKER_RUNS%": runs_section(base_runs, "checker-runs"),
        "%FIX_RUNS%": checks_section(other_checks(main_commit)) + runs_section(fix_runs, "fix-runs"),
        "%PHASES%": phase_table, "%OVERVIEW%": overview, "%BUILD%": build_html, "%CHECK%": check_html, "%DEPS%": deps_html,
        "%ENV%": table([T("項目", "Item"), T("内容", "Value")], env_rows, num_from=9), "%LOGS%": logs,
        "%GPU%": T(f"GPU 使用率の最大値は {gpu_util:.0f}% でした (30 秒ごとに nvidia-smi で記録)。", f"The GPU was at most {gpu_util:.0f}% busy (recorded with nvidia-smi every 30 s).") if gpu_util is not None else "",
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
<html lang="ja" data-lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RIKYU build report — FormalizedFormalLogic/Foundation</title>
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
html[data-lang="ja"] [lang="en"], html[data-lang="en"] [lang="ja"] { display: none !important; }
body { margin: 0; background: var(--page); color: var(--ink); font: 15px/1.7 system-ui, -apple-system, "Segoe UI", "Hiragino Sans", "Noto Sans JP", sans-serif; }
main { max-width: 1120px; margin: 0 auto; padding: 32px 20px 80px; }
header { position: relative; }
h1 { font-size: 26px; line-height: 1.3; margin: 0 0 4px; padding-right: 190px; }
h2 { font-size: 20px; margin: 0 0 12px; }
h3 { font-size: 16px; margin: 28px 0 6px; }
section { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 22px 24px; margin-top: 20px; }
p { margin: 8px 0; max-width: 78ch; }
.lead { max-width: 86ch; }
.muted { color: var(--ink2); font-size: 13px; font-weight: 400; }
.mono, pre, code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12.5px; }
.langs { position: absolute; top: 0; right: 0; display: flex; border: 1px solid var(--border); border-radius: 999px; overflow: hidden; background: var(--surface); }
.langs button { font: inherit; font-size: 13px; padding: 4px 14px; border: 0; background: transparent; color: var(--ink2); cursor: pointer; }
.langs button[aria-pressed="true"] { background: var(--s1); color: #ffffff; font-weight: 600; }
.langs button:focus-visible { outline: 2px solid var(--s1); outline-offset: -2px; }
.tabs { display: flex; flex-wrap: wrap; gap: 4px; margin: 18px 0 0; border-bottom: 1px solid var(--axis); }
.tabs button { font: inherit; font-size: 15px; padding: 8px 16px; border: 0; border-bottom: 3px solid transparent; margin-bottom: -1px; background: transparent; color: var(--ink2); cursor: pointer; }
.tabs button[aria-selected="true"] { color: var(--ink); font-weight: 600; border-bottom-color: var(--s1); }
.tabs button:focus-visible { outline: 2px solid var(--s1); outline-offset: -2px; }
.panel[hidden] { display: none; }
.badges { display: flex; flex-wrap: wrap; gap: 8px; margin: 14px 0 4px; }
.badge { display: inline-block; padding: 4px 12px; border-radius: 999px; border: 1px solid var(--border); background: var(--surface); font-weight: 600; font-size: 14px; }
.badge.ok::first-letter, .ok { color: var(--good-ink); }
.badge.bad::first-letter, .bad { color: var(--critical); }
.ok, .bad { font-weight: 600; }
.badge .mono { font-size: 13px; }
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
tr.group td { background: var(--band); color: var(--ink2); font-size: 12px; line-height: 1.5; padding-top: 8px; overflow-wrap: anywhere; }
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
details.log summary { cursor: pointer; font-weight: 600; font-size: 14px; overflow-wrap: anywhere; }
details.log pre { max-height: 480px; overflow: auto; background: var(--page); border: 1px solid var(--border); border-radius: 6px; padding: 10px 12px; margin: 8px 0 4px; white-space: pre; line-height: 1.45; }
#tip { position: fixed; z-index: 10; pointer-events: none; background: var(--surface); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 4px 16px rgba(0,0,0,0.18); padding: 8px 10px; font-size: 12.5px; line-height: 1.5; max-width: 420px; white-space: pre-line; }
#tip .tip-head { color: var(--ink2); margin-bottom: 2px; }
#tip .tip-row { display: flex; gap: 8px; align-items: baseline; white-space: nowrap; }
#tip .tip-row::before { content: ""; width: 12px; height: 2px; background: var(--c); align-self: center; border-radius: 1px; }
#tip .tip-row b { min-width: 52px; text-align: right; font-variant-numeric: tabular-nums; }
#tip .tip-row span { color: var(--ink2); }
.analysis h3:first-child { margin-top: 4px; }
.analysis ul, .analysis ol { margin: 6px 0; padding-left: 22px; max-width: 86ch; }
.analysis li { margin: 4px 0; overflow-wrap: anywhere; }
.analysis table { margin: 8px 0; }
nav { font-size: 13px; margin-top: 12px; display: flex; flex-wrap: wrap; gap: 4px 16px; }
a { color: var(--s1); }
</style>
</head>
<body>
<main>
<header>
<div class="langs" role="group" aria-label="Language / 言語">
<button type="button" data-set-lang="ja" aria-pressed="true">日本語</button><button type="button" data-set-lang="en" aria-pressed="false">English</button>
</div>
<h1><span lang="ja">RIKYU ビルドレポート — FormalizedFormalLogic/Foundation</span><span lang="en">RIKYU build report — FormalizedFormalLogic/Foundation</span></h1>
<div class="muted"><span lang="ja">実行</span><span lang="en">Run</span> <span class="mono">%RUN%</span></div>
<!--PUBLIC-->
</header>
<div class="tabs" role="tablist">
<button type="button" role="tab" data-tab="build" aria-selected="true"><span lang="ja">ビルドレポート</span><span lang="en">Build report</span></button>
<button type="button" role="tab" data-tab="checkers" aria-selected="false"><span lang="ja">チェッカーの調査</span><span lang="en">The checkers</span></button>
<button type="button" role="tab" data-tab="fix" aria-selected="false"><span lang="ja">Foundation 側の修正</span><span lang="en">The fix in Foundation</span></button>
</div>

<div class="panel" id="tab-build" role="tabpanel">
<div class="badges">%BADGES%</div>
<div class="tiles">%TILES%</div>
<nav>
<a href="#analysis"><span lang="ja">分析</span><span lang="en">Analysis</span></a>
<a href="#phases"><span lang="ja">フェーズ別リソース</span><span lang="en">Resources by phase</span></a>
<a href="#timeline"><span lang="ja">時系列</span><span lang="en">Time series</span></a>
<a href="#build"><span lang="ja">ビルド</span><span lang="en">Build</span></a>
<a href="#check">lake check</a>
<a href="#deps"><span lang="ja">依存取得</span><span lang="en">Dependencies</span></a>
<a href="#env"><span lang="ja">実行環境</span><span lang="en">Environment</span></a>
<a href="#logs"><span lang="ja">ログ</span><span lang="en">Logs</span></a>
</nav>

<section id="analysis" class="analysis"><h2><span lang="ja">分析: 性能とボトルネック</span><span lang="en">Analysis: performance and bottlenecks</span></h2>%ANALYSIS_BUILD%</section>

<section id="phases"><h2><span lang="ja">フェーズ別リソース</span><span lang="en">Resources by phase</span></h2>
<p class="muted"><span lang="ja">CPU 時間はジョブの cgroup (cpu.stat) のフェーズ前後の差分。メモリ・I/O は 2 秒間隔のサンプルから集計 (短いフェーズは「–」)。
書き込み・読み出しはジョブのプロセスが write / read システムコールに渡したバイト数 (/proc/&lt;pid&gt;/io の wchar, rchar) の合計で、
「実際のストレージ読み」はページキャッシュに無くデバイスから読んだ分 (read_bytes) です。</span><span lang="en">CPU time is the difference of the job's cgroup counter (cpu.stat) across the phase. Memory and I/O are
aggregated from samples taken every 2 s (a dash for phases too short to sample). Written and read are the bytes the job's processes passed to the write and read system calls
(wchar and rchar in /proc/&lt;pid&gt;/io); "read from storage" is what was not in the page cache and came from the device (read_bytes).</span></p>
%PHASES%
<p class="muted">%GPU%</p>
</section>

<section id="timeline"><h2><span lang="ja">時系列 (ジョブ全体)</span><span lang="en">Time series (the whole job)</span></h2>
<p class="muted"><span lang="ja">横軸はジョブ開始からの経過時間。背景の縞はフェーズの境界。グラフ上にポインタを置くと値を表示します (キーボードは ← →)。</span><span lang="en">The horizontal axis is time since the job started; the bands in the background are the phases. Point at a chart to read values (or use ← → on the keyboard).</span></p>
<div class="grid2">%OVERVIEW%</div>
</section>

%BUILD%
%CHECK%
%DEPS%

<section id="env"><h2><span lang="ja">実行環境</span><span lang="en">Environment</span></h2>%ENV%</section>

<section id="logs"><h2><span lang="ja">ログ</span><span lang="en">Logs</span></h2>
<p class="muted"><span lang="ja">各行の先頭の数値はフェーズ開始からの秒数です。長いログは先頭と末尾だけを載せています。</span><span lang="en">The number at the start of each line is the time in seconds since the phase began. Long logs are shown as their beginning and end only.</span></p>
%LOGS%</section>
</div>

<div class="panel" id="tab-checkers" role="tabpanel" hidden>
<section class="analysis"><h2><span lang="ja">nanoda・con-leche・con-ron が完走しない理由</span><span lang="en">Why nanoda, con-leche and con-ron do not finish</span></h2>%ANALYSIS_CHECKERS%</section>
%CHECKER_RUNS%
</div>

<div class="panel" id="tab-fix" role="tabpanel" hidden>
<section class="analysis"><h2><span lang="ja">Foundation 側の修正</span><span lang="en">The fix in Foundation</span></h2>%ANALYSIS_FIX%</section>
%FIX_RUNS%
</div>
</main>
<div id="tip" hidden></div>
<script type="application/json" id="data">%DATA%</script>
<script>
"use strict";
const D = JSON.parse(document.getElementById("data").textContent);
const tip = document.getElementById("tip");
const NS = "http://www.w3.org/2000/svg";
let LANG = "ja";
const L = x => (x && typeof x === "object") ? x[LANG] : x;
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
  if (span < 180) return (span < 20 ? s.toFixed(1) : Math.round(s)) + (LANG === "ja" ? " 秒" : " s");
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
  host.replaceChildren();
  const W = 560, H = 210, Lm = 44, R = 12, T = 20, B = 24;
  const span = c.x1 - c.x0, n = c.t.length;
  let ymax = c.ref ? c.ref.y : 0;
  for (const s of c.series) for (const v of s.v) if (v > ymax) ymax = v;
  ymax = niceMax(ymax * 1.02);
  const X = t => Lm + (t - c.x0) / span * (W - Lm - R), Y = v => H - B - v / ymax * (H - T - B);
  if (c.series.length > 1) {
    const lg = document.createElement("div");
    lg.className = "legend";
    for (const s of c.series) {
      const sp = document.createElement("span");
      sp.style.setProperty("--c", "var(--" + s.color + ")");
      sp.textContent = L(s.name);
      lg.appendChild(sp);
    }
    host.appendChild(lg);
  }
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, tabindex: 0, role: "img", "aria-label": c.series.map(s => L(s.name)).join(", ") });
  host.appendChild(svg);
  c.phases.forEach((p, i) => {
    const a = Math.max(p[1], c.x0), b = Math.min(p[2], c.x1);
    if (b <= a) return;
    if (i % 2) el("rect", { x: X(a), y: T, width: X(b) - X(a), height: H - T - B, fill: "var(--band)" }, svg);
    const name = L(p[0]);
    if (X(b) - X(a) > name.length * (LANG === "ja" ? 11 : 6.2) + 6) { const t = el("text", { x: (X(a) + X(b)) / 2, y: 12, "text-anchor": "middle" }, svg); t.textContent = name; }
  });
  for (let i = 0; i <= 4; i++) {
    const v = ymax * i / 4;
    el("line", { x1: Lm, x2: W - R, y1: Y(v), y2: Y(v), stroke: i ? "var(--grid)" : "var(--axis)", "stroke-width": 1 }, svg);
    el("text", { x: Lm - 6, y: Y(v) + 4, "text-anchor": "end" }, svg).textContent = fmtV(v).replace(/\.0+$/, "");
  }
  const step = timeStep(span), base = span < 180 ? c.x0 : 0;  // a short chart counts from its own start
  for (let t = base + Math.ceil((c.x0 - base) / step) * step; t <= c.x1 + 1e-9; t += step) {
    el("line", { x1: X(t), x2: X(t), y1: H - B, y2: H - B + 4, stroke: "var(--axis)" }, svg);
    el("text", { x: X(t), y: H - 6, "text-anchor": "middle" }, svg).textContent = fmtT(t - base, span);
  }
  if (c.ref) {
    el("line", { x1: Lm, x2: W - R, y1: Y(c.ref.y), y2: Y(c.ref.y), stroke: "var(--axis)", "stroke-width": 1 }, svg);
    el("text", { x: W - R - 2, y: Y(c.ref.y) - 4, "text-anchor": "end" }, svg).textContent = L(c.ref.label);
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
    head.textContent = fmtT(t - (span < 180 ? c.x0 : 0), Math.min(span, 7199))
      + (span < 180 ? (LANG === "ja" ? " (フェーズ内)" : " (into the phase)") : "") + (ph ? " — " + L(ph[0]) : "");
    tip.appendChild(head);
    c.series.forEach((s, k) => {
      dots[k].setAttribute("cx", X(t)); dots[k].setAttribute("cy", Y(s.v[i])); dots[k].setAttribute("visibility", "visible");
      const row = document.createElement("div");
      row.className = "tip-row";
      row.style.setProperty("--c", "var(--" + s.color + ")");
      const b = document.createElement("b"); b.textContent = fmtV(s.v[i]) + " " + L(c.unit);
      const sp = document.createElement("span"); sp.textContent = L(s.name);
      row.append(b, sp);
      tip.appendChild(row);
    });
    placeTip(cx, cy);
  }
  function hide() { cur = -1; tip.hidden = true; cross.setAttribute("visibility", "hidden"); dots.forEach(d => d.setAttribute("visibility", "hidden")); }
  svg.addEventListener("pointermove", e => {
    const r = svg.getBoundingClientRect();
    const t = c.x0 + ((e.clientX - r.left) / r.width * W - Lm) / (W - Lm - R) * span;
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
function draw() { document.querySelectorAll(".plot").forEach(h => lineChart(h, D.charts[h.dataset.chart])); }
function setLang(lang, remember) {
  LANG = lang === "en" ? "en" : "ja";
  document.documentElement.lang = LANG;
  document.documentElement.dataset.lang = LANG;
  document.querySelectorAll("[data-set-lang]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.setLang === LANG)));
  tip.hidden = true;
  draw();
  if (remember) { try { localStorage.setItem("rikyu-report-lang", LANG); } catch (e) { /* storage may be unavailable */ } }
}
document.querySelectorAll("[data-set-lang]").forEach(b => b.addEventListener("click", () => setLang(b.dataset.setLang, true)));
document.querySelectorAll("[data-tip-ja]").forEach(row => {
  const show = e => { tip.replaceChildren(); tip.textContent = LANG === "ja" ? row.dataset.tipJa : row.dataset.tipEn; const r = row.getBoundingClientRect(); placeTip(e.clientX || r.left + r.width / 2, e.clientY || r.bottom); };
  row.addEventListener("pointermove", show);
  row.addEventListener("focus", show);
  row.addEventListener("pointerleave", () => { tip.hidden = true; });
  row.addEventListener("blur", () => { tip.hidden = true; });
});
function showTab(name, push) {
  if (!document.getElementById("tab-" + name)) name = "build";
  document.querySelectorAll(".panel").forEach(p => { p.hidden = p.id !== "tab-" + name; });
  document.querySelectorAll("[data-tab]").forEach(b => b.setAttribute("aria-selected", String(b.dataset.tab === name)));
  if (push) history.replaceState(null, "", "#" + name);
}
// A link may point at a tab (#checkers) or at something inside one (#checker-runs): open the tab it is in.
function followHash() {
  const id = decodeURIComponent(location.hash.slice(1));
  if (!id) return;
  if (document.getElementById("tab-" + id)) { showTab(id, false); return; }
  const target = document.getElementById(id), panel = target && target.closest(".panel");
  if (panel) { showTab(panel.id.slice(4), false); target.scrollIntoView(); }
}
document.querySelectorAll("[data-tab]").forEach(b => b.addEventListener("click", () => showTab(b.dataset.tab, true)));
addEventListener("hashchange", followHash);
followHash();
let saved = null;
try { saved = localStorage.getItem("rikyu-report-lang"); } catch (e) { /* storage may be unavailable */ }
const asked = new URLSearchParams(location.search).get("lang");
setLang(asked || saved || ((navigator.language || "ja").toLowerCase().startsWith("ja") ? "ja" : "en"), false);
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
