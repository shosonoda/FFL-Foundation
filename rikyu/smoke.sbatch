#!/bin/bash
#SBATCH --partition=gpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --gpus=1
#SBATCH --time=00:20:00
#SBATCH --signal=B:TERM@120
# Smoke test of the RIKYU setup: install (or restore) the toolchain and bubblewrap, then build a
# dependency-free Lean project and run `lake check` and `lake check --paranoid` on it. A few
# minutes; submit it with `rikyu/rikyu.sh submit smoke`.
source "$FFL_BASE/scripts/job_lib.sh"
monitor_start 1

phase nodeinfo nodeinfo
phase toolchain setup_toolchain || exit 1
phase bwrap setup_bwrap || exit 1
use_toolchain_bin || exit 1

P=$TMP/smoke
mkdir -p "$P" && cd "$P" || exit 1
echo "$FFL_TOOLCHAIN" > lean-toolchain
cat > lakefile.toml <<'EOF'
name = "smoke"
defaultTargets = ["Smoke"]

[[lean_lib]]
name = "Smoke"
EOF
cat > Smoke.lean <<'EOF'
theorem smoke_add (a b : Nat) : a + b = b + a := Nat.add_comm a b

theorem smoke_em (p : Prop) : p ∨ ¬p := Classical.em p
EOF

phase build lake build || exit 1
ls -la; [ -f lake-manifest.json ] || echo "no lake-manifest.json was written"
phase check lake check
rc_check=$?
phase check-paranoid lake check --paranoid
rc_paranoid=$?
phase sizes du -sh .lake "$ELAN_HOME"
log "lake check rc=$rc_check, lake check --paranoid rc=$rc_paranoid"
[ "$rc_check" = 0 ] && [ "$rc_paranoid" = 0 ]
