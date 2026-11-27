#!/bin/bash
#SBATCH --partition=gpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --gpus=2
#SBATCH --time=01:00:00
#SBATCH --signal=B:TERM@120
# Run bundled checkers one at a time on the export that `build_check` saved, to measure what each
# of them needs. `lake check --paranoid` runs them in sequence inside one job, and stops being
# informative once one of them fills the allocation's memory: the job then crawls at the limit
# instead of failing. Here each checker is a phase of its own, sandboxed as Lake sandboxes it, and a
# watchdog kills it when the job's process memory comes within 5% of the limit.
#
#   rikyu/rikyu.sh submit checkers --gpus 2 --yes [FFL_CHECKERS=con-leche:con-ron]
#
# FFL_CHECKERS is a `:`-separated list of runs. A run is a checker (leanchecker,
# leanchecker-paranoid, lean4lean, nanoda, con-leche, con-ron), optionally `@label` to tell two
# runs of one checker apart, optionally `+argument` any number of times:
#
#   FFL_CHECKERS=con-ron+--progress=2000:con-ron@j1+--jobs=1+--progress=2000:nanoda@t32+num_threads=32
#
# The arguments go to the checker's command line; for nanoda, which reads a JSON configuration
# instead, `key=value` arguments set keys of the configuration Lake writes (Lake fixes num_threads
# at 4). FFL_CHECKER_SECONDS caps the time of each run, FFL_CHECKER_GB the process memory of the
# job during a run (default: 95% of the limit).
#
# FFL_EXPORT_DECLS narrows the export, to find which declarations a checker chokes on. It is a
# `/`-separated list of groups, each a `:`-separated list of declaration names; every run is then
# made once per group, on the export of just those declarations and what they depend on:
#
#   FFL_EXPORT_DECLS=Foo.bar/Foo.baz:Foo.qux
source "$FFL_BASE/scripts/job_lib.sh"
: "${FFL_COMMIT:?}"
monitor_start 2

EXPORT=$TMP/export.ndjson
EXPORT_ZST=$FFL_BIG/cache/foundation-export-${FFL_COMMIT:0:12}.ndjson.zst

restore_export() {
  [ -f "$EXPORT_ZST" ] || { echo "no export for this commit: $EXPORT_ZST (run build_check first)"; return 1; }
  zstd -q -d -T"$NCPU" "$EXPORT_ZST" -o "$EXPORT" && ls -la "$EXPORT"
}

anon_bytes() { awk '$1 == "anon" { print $2 }' "$CG/memory.stat"; }

run_checker() {  # NAME ARGS...
  local name=$1 bin=$LEAN_PREFIX/bin cmd limit cap pid rc t0=$SECONDS; shift
  case $name in
    leanchecker | leanchecker-paranoid) cmd=("$bin/$name" --silent --from-export "$@" "$EXPORT") ;;
    lean4lean) cmd=("$bin/lean4lean" "$@" --import "$EXPORT") ;;
    con-leche | con-ron) cmd=("$bin/$name" "$@" "$EXPORT") ;;
    nanoda)
      # The configuration Lake writes (Lake/CLI/Check.lean), with `key=value` arguments laid over it.
      python3 - "$EXPORT" "$@" > "$TMP/nanoda.json" <<'PY' || return 2
import json, sys
cfg = {"use_stdin": False, "export_file_path": sys.argv[1], "permitted_axioms": ["propext", "Quot.sound", "Classical.choice"],
       "unpermitted_axiom_hard_error": False, "num_threads": 4, "nat_extension": True, "string_extension": True}
for arg in sys.argv[2:]:
    key, value = arg.split("=", 1)
    cfg[key] = json.loads(value)
print(json.dumps(cfg))
PY
      echo "configuration: $(cat "$TMP/nanoda.json")"
      cmd=("$bin/nanoda_bin" "$TMP/nanoda.json") ;;
    *) echo "unknown checker: $name"; return 2 ;;
  esac
  limit=$(cat "$CG/memory.max")
  cap=$(( limit / 100 * 95 ))
  [ -n "${FFL_CHECKER_GB:-}" ] && cap=$(( FFL_CHECKER_GB << 30 ))
  echo "+ ${cmd[*]}"
  echo "memory limit of the job: $limit bytes; cap for this run: $(( cap >> 30 )) GiB${FFL_CHECKER_SECONDS:+, ${FFL_CHECKER_SECONDS} s}"
  # The sandbox Lake builds for an external kernel: everything read-only, no network, no home.
  bwrap --ro-bind / / --tmpfs /home --tmpfs /root --tmpfs /run/user --tmpfs /tmp --dir /tmp/home --dev /dev --proc /proc \
    --clearenv --tmpfs /run --tmpfs /var --ro-bind "$TMP" "$TMP" --setenv PATH "$PATH" --setenv LEAN_ABORT_ON_PANIC 1 \
    --setenv HOME /tmp/home --unshare-all --die-with-parent --new-session "${cmd[@]}" &
  pid=$!
  ( while kill -0 "$pid" 2> /dev/null; do
      if [ "$(anon_bytes)" -gt "$cap" ]; then
        echo "watchdog: process memory $(( $(anon_bytes) >> 30 )) GiB exceeds the cap of $(( cap >> 30 )) GiB (limit of the job: $(( limit >> 30 )) GiB); killing $name"
        kill -KILL "$pid"
        break
      fi
      if [ -n "${FFL_CHECKER_SECONDS:-}" ] && [ $(( SECONDS - t0 )) -ge "$FFL_CHECKER_SECONDS" ]; then
        echo "watchdog: time cap of $FFL_CHECKER_SECONDS s reached at $(( $(anon_bytes) >> 30 )) GiB of process memory; killing $name"
        kill -KILL "$pid"
        break
      fi
      sleep 2
    done ) &
  wait "$pid"; rc=$?
  echo "$name: exit code $rc, peak memory of the job so far $(( $(cat "$CG/memory.peak") >> 30 )) GiB"
  return "$rc"
}

sub_export() {  # NAMES (`:`-separated)
  local decls
  IFS=: read -r -a decls <<< "$1"
  cd "$TMP/Foundation" || return 1
  lake env leanexport Foundation -- "${decls[@]}" > "$EXPORT" || return 1
  echo "declarations: ${decls[*]}"
  echo "export of these and what they depend on: $(du -h "$EXPORT" | cut -f1), $(wc -l < "$EXPORT") lines"
}

all_runs() {  # SUFFIX of the phase names
  local run parts name
  for run in "${RUNS[@]}"; do
    IFS=+ read -r -a parts <<< "$run"
    name=${parts[0]%%@*}
    phase "${parts[0]//@/-}$1" run_checker "$name" "${parts[@]:1}" || rc=1
  done
}

phase nodeinfo nodeinfo
phase toolchain setup_toolchain || exit 1
phase bwrap setup_bwrap || exit 1
use_toolchain_bin || exit 1

rc=0
IFS=: read -r -a RUNS <<< "${FFL_CHECKERS:-con-leche:con-ron}"
if [ -n "${FFL_EXPORT_DECLS:-}" ]; then
  phase project restore_project "$TMP/Foundation" || exit 1
  IFS=/ read -r -a DECL_GROUPS <<< "$FFL_EXPORT_DECLS"
  k=0
  for group in "${DECL_GROUPS[@]}"; do
    k=$((k + 1))
    phase "export-d$k" sub_export "$group" || { rc=1; continue; }
    all_runs "-d$k"
  done
else
  phase export-restore restore_export || exit 1
  all_runs ""
fi
exit "$rc"
