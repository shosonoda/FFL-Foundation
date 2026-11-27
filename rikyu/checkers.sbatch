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
# FFL_CHECKERS is a `:`-separated list of leanchecker, leanchecker-paranoid, lean4lean, nanoda,
# con-leche, con-ron (default: con-leche:con-ron). FFL_NANODA_THREADS sets nanoda's thread count
# (Lake fixes it at 4).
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

run_checker() {  # NAME
  local name=$1 bin=$LEAN_PREFIX/bin cmd limit pid rc
  case $name in
    leanchecker | leanchecker-paranoid) cmd=("$bin/$name" --silent --from-export "$EXPORT") ;;
    lean4lean) cmd=("$bin/lean4lean" --import "$EXPORT") ;;
    con-leche | con-ron) cmd=("$bin/$name" "$EXPORT") ;;
    nanoda)
      # The configuration Lake writes (Lake/CLI/Check.lean), with the thread count made a variable.
      printf '{"use_stdin":false,"export_file_path":"%s","permitted_axioms":["propext","Quot.sound","Classical.choice"],"unpermitted_axiom_hard_error":false,"num_threads":%d,"nat_extension":true,"string_extension":true}\n' \
        "$EXPORT" "${FFL_NANODA_THREADS:-4}" > "$TMP/nanoda.json"
      cmd=("$bin/nanoda_bin" "$TMP/nanoda.json") ;;
    *) echo "unknown checker: $name"; return 2 ;;
  esac
  limit=$(cat "$CG/memory.max")
  echo "+ ${cmd[*]}"
  echo "memory limit of the job: $limit bytes"
  # The sandbox Lake builds for an external kernel: everything read-only, no network, no home.
  bwrap --ro-bind / / --tmpfs /home --tmpfs /root --tmpfs /run/user --tmpfs /tmp --dir /tmp/home --dev /dev --proc /proc \
    --clearenv --tmpfs /run --tmpfs /var --ro-bind "$TMP" "$TMP" --setenv PATH "$PATH" --setenv LEAN_ABORT_ON_PANIC 1 \
    --setenv HOME /tmp/home --unshare-all --die-with-parent --new-session "${cmd[@]}" &
  pid=$!
  ( while kill -0 "$pid" 2> /dev/null; do
      if [ "$limit" != max ] && [ "$(anon_bytes)" -gt $(( limit / 100 * 95 )) ]; then
        echo "watchdog: process memory $(( $(anon_bytes) >> 30 )) GiB is within 5% of the limit of $(( limit >> 30 )) GiB; killing $name"
        kill -KILL "$pid"
        break
      fi
      sleep 2
    done ) &
  wait "$pid"; rc=$?
  echo "$name: exit code $rc, peak memory of the job so far $(( $(cat "$CG/memory.peak") >> 30 )) GiB"
  return "$rc"
}

phase nodeinfo nodeinfo
phase toolchain setup_toolchain || exit 1
phase bwrap setup_bwrap || exit 1
use_toolchain_bin || exit 1
phase export-restore restore_export || exit 1

rc=0
IFS=: read -r -a CHECKERS <<< "${FFL_CHECKERS:-con-leche:con-ron}"
for c in "${CHECKERS[@]}"; do
  phase "$c" run_checker "$c" || rc=1
done
exit "$rc"
