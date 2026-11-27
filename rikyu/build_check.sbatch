#!/bin/bash
#SBATCH --partition=gpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --gpus=1
#SBATCH --time=08:00:00
#SBATCH --signal=B:TERM@120
# Build Foundation from source on a RIKYU compute node (Mathlib comes from its cache) and run
# `lake check --paranoid`, recording the resources each phase uses. Submit it with
#
#   rikyu/rikyu.sh submit build_check --yes [--gpus N] [--time HH:MM:SS] [VAR=VALUE...]
#
# Variables:
#   FFL_REUSE_DEPS=0    fetch the dependencies anew instead of restoring their tar (default 1)
#   FFL_REUSE_BUILD=1   restore Foundation's saved build instead of building it (default 0)
#   FFL_SKIP_CHECK=1    do not run `lake check`
#   FFL_CHECK_ARGS=     arguments of `lake check` (default `--paranoid`; empty for the kernel alone)
#   FFL_SKIP_EXPORT=1   do not write the export to group storage
#   FFL_SKIP_SAVE=1     do not save Foundation's build to group storage
#   FFL_CORES=N         run the build on N of the allocated cores (for scaling measurements)
source "$FFL_BASE/scripts/job_lib.sh"
: "${FFL_COMMIT:?}" "${FFL_REPO_URL:?}"
monitor_start 2

P=$TMP/Foundation
DEPS_TAR=    # set once the manifest is there
BUILD_TAR=$FFL_BIG/cache/foundation-build-${FFL_COMMIT:0:12}-$ARCH.tar

fetch_source() {
  mkdir -p "$P" && cd "$P" || return 1
  git init -q . && git remote add origin "$FFL_REPO_URL" || return 1
  git fetch -q --depth 1 origin "$FFL_COMMIT" && git checkout -q FETCH_HEAD || return 1
  git log -1 --format='%H %s'
  echo "$(git ls-files | wc -l) files, $(git ls-files 'Foundation/*.lean' Foundation.lean | wc -l) Lean files in Foundation, $(git ls-files 'Foundation/*.lean' Foundation.lean | xargs cat | wc -l) lines"
  [ "$(cat lean-toolchain)" = "$FFL_TOOLCHAIN" ] || { echo "lean-toolchain differs from $FFL_TOOLCHAIN"; return 1; }
}

# Dependencies (`.lake/packages`, Mathlib's cached build included) are kept as one tar per manifest.
deps_restore() { cd "$P" && mkdir -p .lake && tar -xf "$DEPS_TAR" -C .lake && du -sh .lake/packages; }
deps_fetch() { cd "$P" && lake exe cache get; }
deps_save() {
  cd "$P" && mkdir -p "$FFL_BIG/cache" && tar -cf "$DEPS_TAR.tmp.$$" -C .lake packages && mv "$DEPS_TAR.tmp.$$" "$DEPS_TAR" && ls -la "$DEPS_TAR"
}
# Fails, without building anything, unless every Mathlib module is there from the cache: a guard
# against compiling Mathlib from source by accident.
deps_verify() { cd "$P" && lake build --no-build Mathlib; }

build() {
  cd "$P" || return 1
  if [ -n "${FFL_CORES:-}" ]; then
    local cpus; cpus=$(taskset -cp $$ | sed 's/.*: //')
    echo "restricting the build to $FFL_CORES cores of $cpus"
    LEAN_NUM_THREADS=$FFL_CORES taskset -c "$(python3 -c "import os; print(','.join(map(str, sorted(os.sched_getaffinity(0))[:$FFL_CORES])))")" lake build
  else
    lake build
  fi
}
build_restore() { cd "$P" && tar -xf "$BUILD_TAR" -C .lake && du -sh .lake/build; }
build_save() {
  cd "$P" && mkdir -p "$FFL_BIG/cache" && tar -cf "$BUILD_TAR.tmp.$$" -C .lake build && mv "$BUILD_TAR.tmp.$$" "$BUILD_TAR" && ls -la "$BUILD_TAR"
}
# The export `lake check` replays, written out once more and kept (compressed) on group storage, so
# that a checker can be rerun on it with `lake check --from-export` without building anything.
EXPORT_ZST=$FFL_BIG/cache/foundation-export-${FFL_COMMIT:0:12}.ndjson.zst
export_save() {
  cd "$P" || return 1
  lake env leanexport Foundation > "$TMP/export.ndjson" || return 1
  echo "export: $(du -h "$TMP/export.ndjson" | cut -f1), $(wc -l < "$TMP/export.ndjson") lines"
  mkdir -p "$FFL_BIG/cache"
  # Through a pipe: given a file name, zstd copies the source's group, and the setgid directory's is lost.
  zstd -q -T"$NCPU" -3 < "$TMP/export.ndjson" > "$EXPORT_ZST.tmp.$$" && mv "$EXPORT_ZST.tmp.$$" "$EXPORT_ZST" && ls -la "$EXPORT_ZST"
}
CHECK_ARGS=${FFL_CHECK_ARGS-"--paranoid"}
# shellcheck disable=SC2086
check() { cd "$P" && echo "+ lake check $CHECK_ARGS" && lake check $CHECK_ARGS; }
sizes() {
  cd "$P" || return 1
  echo "== disk usage"; du -sh .lake/build .lake/packages .lake/packages/* "$ELAN_HOME" 2>/dev/null
  echo "== .lake (top level)"; du -sh .lake/* 2>/dev/null
  echo "== file counts"; echo "build: $(find .lake/build -type f | wc -l) files; packages: $(find .lake/packages -type f | wc -l) files"
  echo "== largest files outside packages"; find .lake -path .lake/packages -prune -o -type f -size +200M -printf '%s %p\n' | sort -rn | sed -n '1,20p'
  echo "== scratch"; df -h /tmp
}

phase nodeinfo nodeinfo
phase toolchain setup_toolchain || exit 1
phase bwrap setup_bwrap || exit 1
phase source fetch_source || exit 1
cd "$P" || exit 1
use_toolchain_bin || exit 1
DEPS_TAR=$FFL_BIG/cache/lake-packages-$(sha256sum lake-manifest.json | cut -c1-16)-$ARCH.tar

if [ "${FFL_REUSE_DEPS:-1}" = 1 ] && [ -f "$DEPS_TAR" ]; then
  phase deps-restore deps_restore || exit 1
else
  phase deps-fetch deps_fetch || exit 1
  phase deps-save deps_save
fi
phase deps-verify deps_verify || { log "Mathlib is not complete from its cache; refusing to build it from source"; exit 1; }

if [ "${FFL_REUSE_BUILD:-0}" = 1 ] && [ -f "$BUILD_TAR" ]; then
  phase build-restore build_restore || exit 1
  phase build-noop build || exit 1
else
  phase build build || exit 1
  phase build-noop build
  [ "${FFL_SKIP_SAVE:-0}" = 1 ] || phase build-save build_save
fi

[ "${FFL_SKIP_EXPORT:-0}" = 1 ] || phase export export_save

rc=0
if [ "${FFL_SKIP_CHECK:-0}" != 1 ]; then
  phase check check; rc=$?
  log "lake check $CHECK_ARGS: rc=$rc"
fi
phase sizes sizes
exit "$rc"
