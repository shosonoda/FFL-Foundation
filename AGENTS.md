# Foundation Project Instructions

- Before committing or submitting PRs, read **`contribute/index.md`**.
- Before writing or refactoring proofs, read **`contribute/style.md`**, **`contribute/refactoring.md`**.
- Before porting anything from AlphaCentauri, read **`contribute/alpha-centauri.md`**.
- In a PR body, the `## Comment` section is written by a human: never fill in, edit, or remove it. Leave it empty and put everything else under `## AI Summary`.

## Setup

Proof work in this repository uses two things, and each has to be enabled once per client:

- the **`lean4` plugin** from the `lean4-skills` marketplace (`cameronfreer/lean4-skills`), which
  provides `/lean4:autoprove` and its siblings;
- the **`lean-lsp` MCP server**, launched as `uvx lean-lsp-mcp` (requires `uv` and `ripgrep`).

Claude Code:

```
/plugin marketplace add cameronfreer/lean4-skills
/plugin install lean4@lean4-skills
```

and it picks the MCP server up from `.mcp.json` in this repository.

Codex:

```
codex plugin marketplace add cameronfreer/lean4-skills
codex plugin add lean4@lean4-skills
codex mcp add lean-lsp -- uvx lean-lsp-mcp
```

Codex does not read `.mcp.json`, so the MCP server has to be registered separately; the command
above writes it into `~/.codex/config.toml`.

## Agent configuration

This file is the project's only instruction file: no `CLAUDE.md` is checked in, and Claude Code
reads this one through its built-in `agents-md` plugin.

Shared, tool-independent definitions live in `.agents/`: roles under `.agents/roles/`, skills under
`.agents/skills/`. Each client picks them up its own way — see [`.agents/README.md`](.agents/README.md)
for the layout and for what to do when adding a client.

Delegate matching work to these roles when the client exposes them:

- `lean4-proof-writer`: formalize a new Lean proof from an already-decided mathematical plan.
- `lean4-proof-refactorer`: clean up an existing proof that already compiles without `sorry`.

## RIKYU

This fork is built and checked on RIKYU, RIKEN R-CCS's GB200 cluster. `rikyu/rikyu.sh` drives it from
the local machine; read [`rikyu/README.md`](rikyu/README.md) before running anything there. Account
settings and keys are in `localdata/` (git-ignored; template `rikyu/rikyu.env.example`) and never go
into a tracked file, a log, or a prompt.

- **Compute nodes only.** Work runs as Slurm batch jobs submitted with
  `rikyu/rikyu.sh submit <job> --yes`; the login node is for `ssh`, `squeue` and reading logs. A
  batch job survives a dropped connection, so no `tmux` is needed.
- **`--gpus` is what is billed**, 300 yen per GPU-hour, also for CPU-only work: 1 GPU brings 32 cores
  and 400 GB. `submit` refuses a job whose worst-case cost (GPUs × time limit) exceeds
  `RIKYU_BUDGET_YEN`; `rikyu/rikyu.sh cost` shows what has been spent.
- **Build in node-local scratch** (`/tmp`, NVMe), never on `/data1`, which is HDD-backed Lustre. What
  must persist goes to group storage (`RIKYU_BIG`) as a few large tars; the 50 GB home holds scripts
  only.
- **Mathlib comes from its cache** (`lake exe cache get`), never from source; `build_check` aborts
  rather than compile it.
- **Progress and results:** `rikyu/rikyu.sh status` while a job runs, `rikyu/rikyu.sh report` for the
  HTML report of a run (`rikyu/runs/<run>/report.html`, git-ignored).
- **`lake check` passes on RIKYU; `lake check --paranoid` does not** (Lean v4.36.0), for two
  reasons outside Foundation: `leanchecker-paranoid` aborts on start under the nodes' 64 KiB-page
  kernel, and `nanoda` overflows its stack on a proof in Lean's own `Std.Time`. Do not work around
  either by swapping a checker binary without the user's say-so. See the README and the published
  report.
- **Keep proofs checkable by the external kernels.** `con-leche`, `con-ron` and `nanoda` do not
  finish a `rfl`, or a `simp` that unfolds a definition, when it identifies two differently built
  copies of a large formula (the provability predicate, a fixed point, their codes). Rewrite with a
  small named equation instead, or state the step for a general argument; test with
  `lake env leanexport Foundation -- <declaration>` and `con-ron --progress=1`.
- **Give checkers memory, not cores.** They run one after another on 1 to 16 threads, and a job
  that reaches its memory limit crawls instead of failing, billed until its time limit.
- On the local machine, delegate log reading and other bulky work to subagents; the report script
  and `status` exist so that logs need not be read in full.
