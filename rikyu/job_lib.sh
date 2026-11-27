# Shared functions of the RIKYU job scripts; sourced by the *.sbatch files on a compute node (bash).
#
# `rikyu.sh submit` exports FFL_BASE, FFL_BIG, FFL_RUN and FFL_TOOLCHAIN: sbatch runs a spooled copy
# of the script, so the script's own location says nothing about where the others are.
#
# Layout:
#   $FFL_BASE/scripts   these scripts (home, small)
#   $RUN                logs of this run, on group storage: readable from the login node while it runs
#   $TMP                node-local NVMe scratch, where everything is built; deleted when the job ends
#   $FFL_BIG/{elan,tools,cache}   one tar per toolchain / dependency set, restored into $TMP
# Nothing is built on /data1: it is HDD-backed Lustre, and reading thousands of small `.olean` files
# from it is an order of magnitude slower than from the scratch disk.
set -uo pipefail
: "${FFL_BASE:?}" "${FFL_BIG:?}" "${FFL_RUN:?}" "${FFL_TOOLCHAIN:?}" "${SLURM_JOB_ID:?}"

SCRIPTS=$FFL_BASE/scripts
RUN=$FFL_BIG/runs/$FFL_RUN
TMP=/tmp/ffl-$SLURM_JOB_ID
ARCH=$(uname -m)
NCPU=$(nproc)
YEN_PER_GPU_HOUR=${FFL_YEN_PER_GPU_HOUR:-300}
JOB_T0=$(date +%s)

export FFL_SCRATCH=$TMP
export LEAN_NUM_THREADS=$NCPU            # Lean otherwise sizes its pool by the whole node (144 cores)
export ELAN_HOME=$TMP/elan
export XDG_CACHE_HOME=$TMP/xdg-cache
export MATHLIB_CACHE_DIR=$TMP/mathlib-ltar
export MATHLIB_NO_CACHE_ON_UPDATE=1
export PATH=$TMP/bin:$ELAN_HOME/bin:$PATH
mkdir -p "$RUN" "$TMP/bin"
[ -z "${FFL_COMMIT:-}" ] || echo "$FFL_COMMIT" > "$RUN/commit"

# The cgroup of the whole job: its cpu.stat counts every process of the job and nothing else.
CG=/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup | sed -E 's#(/job_[0-9]+).*#\1#')
cg_cpu() {  # -> "usage_usec user_usec system_usec"
  awk '$1=="usage_usec"{u=$2} $1=="user_usec"{us=$2} $1=="system_usec"{s=$2} END{printf "%d %d %d", u, us, s}' \
    "$CG/cpu.stat" 2>/dev/null || printf '0 0 0'
}

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$RUN/job.log"; }

# phase NAME CMD ARGS... : run CMD as one logged phase. Its output goes, time-stamped, to
# $RUN/NAME.log; wall time, exit code and the job's CPU time go to $RUN/phases.jsonl. CMD runs in a
# subshell, so it cannot change this shell's environment. Returns CMD's exit code.
CUR_PHASE=
phase() {
  local name=$1; shift
  local t0 t1 rc c0 c1
  echo "$name" > "$RUN/phase"
  log "> $name"
  t0=$(date +%s.%N); read -r -a c0 <<<"$(cg_cpu)"
  CUR_PHASE=$name
  # In the background and `wait`ed for, so that the TERM trap fires at once and not after the phase.
  { "$@" 2>&1 | python3 "$SCRIPTS/ts.py" "$RUN/$name.log"; exit "${PIPESTATUS[0]}"; } &
  wait $!; rc=$?
  CUR_PHASE=
  t1=$(date +%s.%N); read -r -a c1 <<<"$(cg_cpu)"
  printf '{"phase":"%s","t0":%s,"t1":%s,"rc":%d,"cpu_usec":%d,"user_usec":%d,"sys_usec":%d,"ncpu":%d}\n' \
    "$name" "$t0" "$t1" "$rc" $((c1[0]-c0[0])) $((c1[1]-c0[1])) $((c1[2]-c0[2])) "$NCPU" >> "$RUN/phases.jsonl"
  echo idle > "$RUN/phase"
  log "< $name: rc=$rc wall=$(awk -v a="$t0" -v b="$t1" 'BEGIN{printf "%.1f", b-a}')s cpu=$(( (c1[0]-c0[0]) / 1000000 ))s"
  return "$rc"
}

monitor_start() {  # [interval]
  python3 "$SCRIPTS/resmon.py" "$RUN" "${1:-2}" > "$RUN/resmon.err" 2>&1 &
  MON_PID=$!
}

finish() {
  local rc=$?
  [ -n "${MON_PID:-}" ] && kill "$MON_PID" 2>/dev/null
  local el=$(( $(date +%s) - JOB_T0 ))
  local gpus=${SLURM_GPUS:-${SLURM_JOB_GPUS:+1}}; gpus=${gpus:-1}
  log "job $SLURM_JOB_ID done: rc=$rc elapsed=${el}s gpus=$gpus cost~$(( el * gpus * YEN_PER_GPU_HOUR / 3600 )) yen"
  echo "$rc" > "$RUN/exit_code"
  echo done > "$RUN/phase"
  chmod -R u+w "$TMP" 2>/dev/null; rm -rf "$TMP"
  exit "$rc"
}
on_term() {
  log "TERM received (time limit or scancel) during phase '${CUR_PHASE:-none}'"
  [ -n "$CUR_PHASE" ] && printf '{"phase":"%s","interrupted":true,"t1":%s}\n' "$CUR_PHASE" "$(date +%s.%N)" >> "$RUN/phases.jsonl"
  exit 143
}
trap finish EXIT
trap on_term TERM INT

nodeinfo() {
  echo "== job"; scontrol show job "$SLURM_JOB_ID" 2>&1 | sed -n '1,40p'
  echo "== host"; hostname; uname -a; sed -n '1,4p' /etc/os-release
  echo "== cpu"; lscpu | grep -E 'Architecture|Model name|^CPU\(s\)|Thread|Core|Socket|NUMA node\(s\)|max MHz|L1d|L2|L3'
  echo "nproc=$NCPU affinity=$(taskset -cp $$ | sed 's/.*: //')"
  echo "== numa"; numactl -H 2>/dev/null | sed -n '1,6p'
  echo "== memory"; free -g | sed -n '1,2p'; echo "cgroup=$CG memory.max=$(cat "$CG/memory.max" 2>/dev/null)"
  echo "== filesystems"; df -hT /tmp /dev/shm "$FFL_BIG" "$HOME" 2>&1
  echo "== gpu"; nvidia-smi --query-gpu=index,name,memory.total,utilization.gpu --format=csv 2>&1
  echo "== env"; echo "LEAN_NUM_THREADS=$LEAN_NUM_THREADS TMP=$TMP RUN=$RUN"; ulimit -a | grep -E 'open files|max user processes|stack size|virtual memory'
  echo "== page size"; getconf PAGESIZE
  echo "== tools"; for t in git curl python3 zstd pigz gcc bwrap apptainer; do printf '%s=%s ' "$t" "$(command -v $t || echo -)"; done; echo
  echo "== kernel sandbox"; echo "userns_clone=$(cat /proc/sys/kernel/unprivileged_userns_clone 2>/dev/null) max_user_namespaces=$(cat /proc/sys/user/max_user_namespaces 2>/dev/null) apparmor_restrict=$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null)"
}

# The toolchain is kept as one tar on group storage and unpacked into scratch; the first job that
# needs a toolchain downloads it with elan and writes the tar.
toolchain_tar() { echo "$FFL_BIG/elan/elan-$(printf %s "$FFL_TOOLCHAIN" | tr -c 'A-Za-z0-9.' '_')-$ARCH.tar"; }
setup_toolchain() {
  local tar; tar=$(toolchain_tar)
  if [ -f "$tar" ]; then
    echo "restoring $tar ($(du -h "$tar" | cut -f1))"
    tar -xf "$tar" -C "$TMP" || return 1
  else
    echo "downloading $FFL_TOOLCHAIN with elan"
    curl -sSfL https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -o "$TMP/elan-init.sh" || return 1
    sh "$TMP/elan-init.sh" -y --no-modify-path --default-toolchain none || return 1
    elan toolchain install "$FFL_TOOLCHAIN" || return 1
    elan default "$FFL_TOOLCHAIN" || return 1
    mkdir -p "$FFL_BIG/elan"
    tar -cf "$tar.tmp.$$" -C "$TMP" elan && mv "$tar.tmp.$$" "$tar" || return 1
    echo "saved $tar ($(du -h "$tar" | cut -f1))"
  fi
  lean --version && lake --version
  echo "prefix: $(lean --print-prefix)"; ls "$(lean --print-prefix)/bin"
}

# `lake check` needs bubblewrap, which RIKYU does not install. Its Ubuntu package is fetched and
# verified against the archive's signed index (see fetch_bwrap.sh), and the binary kept on group
# storage; the job runs a copy in scratch.
setup_bwrap() {
  local bin=$FFL_BIG/tools/bwrap-$ARCH
  if [ ! -x "$bin" ]; then
    bash "$SCRIPTS/fetch_bwrap.sh" "$TMP/bwrap-fetch" "$bin" || return 1
  fi
  cp "$bin" "$TMP/bin/bwrap" && chmod 755 "$TMP/bin/bwrap" || return 1
  bwrap --version
  bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /home --unshare-net --unshare-pid --die-with-parent \
    sh -c 'echo "sandbox ok: uid=$(id -u) home-entries=$(ls /home | wc -l)"'
}

# Check out $FFL_COMMIT into DIR and restore the dependencies and the build that `build_check` saved
# for it, so that tools which load the project's `.olean` files can run without building anything.
restore_project() {  # DIR
  local dir=$1 deps build
  mkdir -p "$dir" && cd "$dir" || return 1
  git init -q . && git remote add origin "${FFL_REPO_URL:?}" || return 1
  git fetch -q --depth 1 origin "${FFL_COMMIT:?}" && git checkout -q FETCH_HEAD || return 1
  deps=$FFL_BIG/cache/lake-packages-$(sha256sum lake-manifest.json | cut -c1-16)-$ARCH.tar
  build=$FFL_BIG/cache/foundation-build-${FFL_COMMIT:0:12}-$ARCH.tar
  [ -f "$deps" ] && [ -f "$build" ] || { echo "missing $deps or $build: run build_check on this commit first"; return 1; }
  mkdir -p .lake && tar -xf "$deps" -C .lake && tar -xf "$build" -C .lake || return 1
  git log -1 --format='%H %s'
}

# After the toolchain is in place: put the real binaries ahead of elan's shims, because a sandbox
# that does not pass ELAN_HOME on cannot resolve the shims.
use_toolchain_bin() {
  LEAN_PREFIX=$(lean --print-prefix) || return 1
  export PATH=$LEAN_PREFIX/bin:$PATH
  export COMPARATOR_BWRAP=$TMP/bin/bwrap
}
