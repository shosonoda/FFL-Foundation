# Building on RIKYU

Scripts for building this repository on [RIKYU](https://docs.r-ccs.riken.jp/rikyu/ja/), RIKEN R-CCS's
NVIDIA GB200 cluster, and for measuring what the build costs there.

`rikyu.sh` is the only script run on the local machine. It talks to the login node over `ssh` and
submits Slurm batch jobs; everything else here runs inside those jobs on a compute node.

## Setup

1. Copy `rikyu.env.example` to `localdata/rikyu.env` and fill in the account (`localdata/` is
   git-ignored and also holds the API key of RIKYU's LLM service, which these scripts do not use).
2. Register an ssh public key in the RIKYU portal, then check the connection:

   ```
   rikyu/rikyu.sh check
   ```

3. Run the smoke test once. It installs the Lean toolchain and `bubblewrap` on group storage and
   runs `lake check --paranoid` on a dependency-free project (a few minutes, a few yen):

   ```
   rikyu/rikyu.sh submit smoke --yes
   rikyu/rikyu.sh wait
   ```

## Building and checking Foundation

```
rikyu/rikyu.sh submit build_check --yes      # 1 GPU = 32 cores + 400 GB, 8 h limit
rikyu/rikyu.sh status                        # queue, phases so far, live CPU and memory
rikyu/rikyu.sh tail                          # end of the current phase's log
rikyu/rikyu.sh report                        # fetch the logs, write rikyu/runs/<run>/report.html
rikyu/rikyu.sh publish                       # the report again, without account names, as docs/index.html
rikyu/rikyu.sh cost                          # GPU-hours and yen spent by our jobs this month
```

GitHub Pages serves `docs/` of the `rikyu` branch, so committing and pushing what `publish` wrote
updates the public report. The logs of a run name the account, the project and the storage servers'
addresses; `publish` replaces them, and `rikyu/runs/` itself stays out of git.

The job clones the commit checked out locally from `origin` (push it first), restores or fetches
the dependencies (Mathlib comes from `lake exe cache get`, never from source), builds the default
target, and runs `lake check --paranoid`. `submit` without `--yes` is a dry run. A job is a Slurm
batch job, so it keeps running when the local machine disconnects.

Options of `build_check`, given as `VAR=VALUE` after the job name:

| Variable | Effect |
|---|---|
| `FFL_REUSE_DEPS=0` | fetch the dependencies anew instead of restoring their tar |
| `FFL_REUSE_BUILD=1` | restore Foundation's saved build instead of building it |
| `FFL_SKIP_CHECK=1` | do not run `lake check` |
| `FFL_CHECK_ARGS=` | arguments of `lake check`: `--paranoid` by default, empty for Lean's kernel alone |
| `FFL_SKIP_EXPORT=1` | do not write the export to group storage |
| `FFL_SKIP_SAVE=1` | do not save Foundation's build to group storage |
| `FFL_CORES=N` | run the build on `N` of the allocated cores (scaling measurements) |

## Other jobs

| Job | What it does |
|---|---|
| `smoke` | toolchain, `bubblewrap`, and `lake check [--paranoid]` on a dependency-free project |
| `build_check` | the build and `lake check` of Foundation, described above |
| `checkers` | runs bundled checkers one at a time on the export `build_check` saved, each sandboxed as Lake sandboxes it, with caps on time and memory so that a checker is stopped before it fills the allocation. `FFL_CHECKERS` lists the runs and their arguments, `FFL_EXPORT_DECLS` narrows the export to a few declarations and what they depend on; see the head of the script |
| `diag_paranoid` | records why `leanchecker-paranoid` cannot start on RIKYU |

## What to expect (Lean v4.36.0, measured 2026-11-27)

- **Build:** 6.5 minutes on 1 GPU (32 cores). The import graph has a chain of 80 modules that takes
  6.4 minutes by itself, so more cores do not help: 8 cores build in 6.8 minutes, 144 cores in 6.8
  minutes, 1 core in 22.5 minutes. Request 1 GPU.
- **`lake check`** (Lean's kernel alone): passes, 8 minutes, 1 thread.
- **`lake check --paranoid`: does not pass**, for two reasons that are not in Foundation.
  - `leanchecker-paranoid` aborts on start. It is the one binary linked against mimalloc at secure
    level 3, and the nodes' kernel has 64 KiB pages, on which that allocator cannot place its guard
    pages. No environment variable changes this; `diag_paranoid` records the evidence. It has to run
    on a machine with 4 KiB pages, on the saved export (`lake check --paranoid --from-export`).
  - `nanoda` overflows its stack on a proof in Lean's own `Std.Time`
    (`Std.Time.Nanosecond.Offset.toWeeks`, a `decide +kernel`), which the export contains.
  - `lean4lean`, `con-leche`, `con-ron` and Lean's kernel accept: 23 minutes in all, 63 GiB.
- **Before commit `ea378d5c`** `nanoda`, `con-leche` and `con-ron` never finished twelve theorems
  around `consistent_eq`, and used all the memory they were given (800 GB was not enough). The
  identification of two differently built copies of a large formula, left to a single `rfl` or to
  a `simp` that unfolds, is what they cannot do; the report's second and third tabs have the
  story. To test a declaration against them:

  ```
  rikyu/rikyu.sh submit checkers --yes FFL_CHECKER_SECONDS=200 FFL_CHECKER_GB=150 \
    FFL_EXPORT_DECLS=FFL.FirstOrder.Arithmetic.Bootstrapping.consistent_eq \
    FFL_CHECKERS=leanchecker:lean4lean:nanoda+num_threads=16:con-ron+--progress=1
  ```

  The same can be done on any machine with the toolchain: `lake env leanexport Foundation --
  <declaration> > x.ndjson`, then `con-ron --progress=1 x.ndjson`.
- **Memory is the limit that bites.** A checker that reaches the allocation's memory limit is not
  killed: the job crawls on in reclaim, and keeps being billed until its time limit. `checkers`
  stops a run that comes close.

## What RIKYU looks like

| | |
|---|---|
| Compute node | 2 × NVIDIA Grace (Neoverse-V2, 144 cores, aarch64), 1.7 TB RAM, 4 × GB200 GPU, Ubuntu 24.04, kernel with **64 KiB pages** |
| Partition | `gpu` (default), time limit 4 days |
| Allocation | `--gpus` is mandatory, even for CPU work: 1 GPU brings 32 cores and 400 GB, 4 GPUs the whole node |
| Charge | 300 yen per GPU-hour of allocation; CPU and memory are not billed separately |
| Home | `/home/$USER`, 50 GB, Lustre on SSD |
| Group storage | `/data1/<project>`, 1 TB, Lustre on **HDD**: slow for many small files |
| Scratch | `/tmp` on the compute node, NVMe (xfs), 1.5 TB per GPU, deleted when the job ends |
| Network | compute nodes reach GitHub, the Lean release server and Mathlib's cache directly |

Consequences the scripts are built around:

- **Build in scratch, keep tars on group storage.** A Lean build reads and writes thousands of
  small files. Each job unpacks the toolchain and the dependencies from one tar each into
  `/tmp/ffl-<jobid>` and builds there.
- **Set `LEAN_NUM_THREADS`.** Lean otherwise sizes its thread pool by the 144 cores of the node
  instead of the cores of the allocation.
- **`bubblewrap` is not installed**, and `lake check` needs it. `fetch_bwrap.sh` downloads Ubuntu's
  package, verifies it against the archive's signed index, and extracts the binary; unprivileged
  user namespaces are enabled on the nodes, so it runs without setuid.
- **Slurm commands need a login shell** (`bash -lc`), which is where `SLURM_CONF_SERVER` is set.
- **The page size is 64 KiB.** Binaries built for 4 KiB pages may not run (see `leanchecker-paranoid`
  above), and `/proc/<pid>/io` counts written bytes in whole pages, several times too high for the
  small files of a Lean build; the report uses the bytes passed to `write` instead.

## Layout on RIKYU

```
~/work/FFL-Foundation/scripts/      this directory (`rikyu.sh push`)
~/work/FFL-Foundation/runs      ->  /data1/<project>/FFL-Foundation/runs
/data1/<project>/FFL-Foundation/
  elan/     one tar per toolchain
  tools/    bwrap
  cache/    lake-packages-<manifest hash>.tar, foundation-build-<commit>.tar
  runs/<run>/   logs of one job
```

## Logs of a run

| File | Contents |
|---|---|
| `phases.jsonl` | one line per phase: start, end, exit code, CPU time of the job's cgroup |
| `<phase>.log` | output of the phase, each line prefixed with the seconds since the phase began |
| `resmon.jsonl` | a sample every 2 s: CPU time of the allocated cores, the job cgroup's CPU, memory, I/O and pressure counters, every active process, scratch-disk and network counters |
| `procs.jsonl` | every process of the job, once: pid, command line, start |
| `sacct.txt` | Slurm's accounting of the job (written by `rikyu.sh fetch`) |
| `job.log`, `slurm-<jobid>.out` | phase boundaries; everything the job printed |

`report.py` turns these into `report.html`, in Japanese and English with a switch on the page. Runs
of the same commit that were fetched next to it are quoted too: builds with other core counts,
`checkers` runs, `diag_paranoid`. The analysis section is the one part written by hand; it is kept in
`rikyu/analysis/<run>.ja.html` and `<run>.en.html`.
