#!/bin/bash
#SBATCH --partition=gpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --gpus=1
#SBATCH --time=00:15:00
#SBATCH --signal=B:TERM@120
# Why `lake check --paranoid` fails on RIKYU: `leanchecker-paranoid` links mimalloc at secure level 3
# (guard pages), and aborts on start under the nodes' 64 KiB-page kernel, before it reads anything.
# This job records the evidence: the crash, mimalloc's own messages, the system calls before the
# fault, and that reporting a 4 KiB page size to the binary does not rescue it. About a minute.
source "$FFL_BASE/scripts/job_lib.sh"

evidence() {
  local bin; bin=$(lean --print-prefix)/bin
  local p=$bin/leanchecker-paranoid
  cd "$TMP" || return 1
  echo "== system"; echo "page size: $(getconf PAGESIZE)"; uname -srm
  echo "== plain run of leanchecker-paranoid --help, six times (exit codes; 134 = SIGABRT, 139 = SIGSEGV)"
  # Each crashing command is followed by another one inside a subshell whose stderr is discarded:
  # that keeps bash's own "Segmentation fault" notices out of the log.
  for _ in 1 2 3 4 5 6; do ( "$p" --help > /dev/null 2>&1; printf '%s ' $? ) 2> /dev/null; done; echo
  echo "== mimalloc's report (MIMALLOC_VERBOSE=1), three runs: the symptom varies, as memory corruption does"
  for _ in 1 2 3; do
    ( MIMALLOC_VERBOSE=1 MIMALLOC_SHOW_ERRORS=1 "$p" --help 2>&1; : ) 2> /dev/null | grep -v -E '^(mimalloc: )?option' | sed -n '1,9p'; echo "--"
  done
  if command -v strace > /dev/null; then
    echo "== last system calls before the fault"
    ( strace -f -o strace.txt "$p" --help > /dev/null 2>&1; : ) 2> /dev/null
    grep -E 'mprotect|madvise|SIG|killed' strace.txt | tail -n 12
  fi
  echo "== with a shim that reports a 4 KiB page size (LD_PRELOAD overriding sysconf and getpagesize)"
  cat > shim.c <<'EOF'
#define _GNU_SOURCE
#include <dlfcn.h>
#include <unistd.h>
long sysconf(int name) {
  static long (*real)(int);
  if (!real) real = (long (*)(int))dlsym(RTLD_NEXT, "sysconf");
  return name == _SC_PAGESIZE ? 4096 : real(name);
}
int getpagesize(void) { return 4096; }
EOF
  gcc -O2 -shared -fPIC -o shim.so shim.c -ldl || return 1
  ( LD_PRELOAD=$TMP/shim.so MIMALLOC_VERBOSE=1 "$p" --help 2>&1; : ) 2> /dev/null | grep -v -E '^(mimalloc: )?option' | sed -n '1,10p'
  ( LD_PRELOAD=$TMP/shim.so "$p" --help > /dev/null 2>&1; echo "exit code with the shim: $?" ) 2> /dev/null
  echo "== how the binary is built (lean4 v4.36.0, src/runtime/CMakeLists.txt)"
  echo "add_mimalloc_variant(mimalloc_paranoid STATIC 3 ...)   # -DMI_SECURE=3; the default allocator uses LEAN_MI_SECURE=0"
}

phase nodeinfo nodeinfo
phase toolchain setup_toolchain || exit 1
use_toolchain_bin || exit 1
phase evidence evidence
