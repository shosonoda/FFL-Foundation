#!/usr/bin/env bash
# Local driver for building this repository on RIKYU (RIKEN R-CCS). Run it from your own machine;
# it talks to the login node over ssh and submits Slurm jobs, which do all the work on a compute
# node. Account settings come from `localdata/rikyu.env` (git-ignored; template: rikyu.env.example).
#
#   rikyu/rikyu.sh check                         connectivity and partition state
#   rikyu/rikyu.sh push                          copy rikyu/ to RIKYU
#   rikyu/rikyu.sh submit <job> [options] [VAR=VALUE...]
#                                                submit rikyu/<job>.sbatch (pushes first)
#       --gpus N         1..4; one GPU brings 32 cores and 400 GB (default 1)
#       --time HH:MM:SS  time limit (default: the script's #SBATCH --time)
#       --commit REV     the commit the job clones and keys its caches by (default: HEAD)
#       --yes            really submit; without it the command only prints what it would do
#   rikyu/rikyu.sh status [run]                  queue, phases and live resource use of a run
#   rikyu/rikyu.sh wait [run]                    block until the run's job has ended, then show status
#   rikyu/rikyu.sh tail [run] [phase] [lines]    end of a phase log (default: the current phase)
#   rikyu/rikyu.sh fetch [run]                   copy the run's logs to rikyu/runs/<run>/
#   rikyu/rikyu.sh report [run]                  fetch, then write rikyu/runs/<run>/report.html
#   rikyu/rikyu.sh publish [run]                 report, plus a copy without account names in docs/index.html,
#                                                which GitHub Pages serves from the `rikyu` branch
#   rikyu/rikyu.sh cost [since]                  GPU-hours and yen of our jobs (default: this month)
#
# [run] defaults to the most recent run.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
ENV=$ROOT/localdata/rikyu.env
[ -f "$ENV" ] || { echo "missing $ENV (copy rikyu/rikyu.env.example)" >&2; exit 1; }
# shellcheck disable=SC1090
source "$ENV"
: "${RIKYU_HOST:?}" "${RIKYU_USER:?}" "${RIKYU_ACCOUNT:?}" "${RIKYU_BASE:?}" "${RIKYU_BIG:?}"
PARTITION=${RIKYU_PARTITION:-gpu}
YEN=${RIKYU_YEN_PER_GPU_HOUR:-300}
BUDGET=${RIKYU_BUDGET_YEN:-10000}
PREFIX=${RIKYU_PREFIX:-ffl-}
BASE_REL=${RIKYU_BASE#\~/}                      # relative to the remote home, for rsync
case $RIKYU_BASE in "~/"*) BASE_ABS="\$HOME/$BASE_REL" ;; *) BASE_ABS=$RIKYU_BASE ;; esac   # for the remote shell to expand
RSH="ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=30"
SSH=($RSH "$RIKYU_USER@$RIKYU_HOST")

remote() { "${SSH[@]}" "bash -lc $(printf '%q' "$1")"; }   # Slurm only works in a login shell

latest_run() { remote "ls -1 $RIKYU_BIG/runs 2>/dev/null | tail -n 1"; }

cmd=${1:-help}; shift || true
case $cmd in
check)
  remote "hostname; echo \"partition $PARTITION:\"; sinfo -h -p $PARTITION -o '%D nodes %T' | sort -k3; squeue -u \$USER"
  ;;
push)
  remote "mkdir -p $RIKYU_BASE/scripts $RIKYU_BIG/runs && ln -sfn $RIKYU_BIG/runs $RIKYU_BASE/runs && ln -sfn $RIKYU_BIG $RIKYU_BASE/data"
  rsync -a --delete --exclude runs/ --exclude __pycache__/ -e "$RSH" "$ROOT/rikyu/" "$RIKYU_USER@$RIKYU_HOST:$BASE_REL/scripts/"
  echo "pushed rikyu/ to $RIKYU_HOST:$RIKYU_BASE/scripts"
  ;;
submit)
  job=${1:?job name}; shift
  script=$ROOT/rikyu/$job.sbatch
  [ -f "$script" ] || { echo "no such job: $script" >&2; exit 1; }
  gpus=1 yes=0 vars=() rev=HEAD
  time=$(sed -n 's/^#SBATCH --time=//p' "$script")
  while [ $# -gt 0 ]; do
    case $1 in
      --gpus) gpus=$2; shift 2 ;;
      --time) time=$2; shift 2 ;;
      --commit) rev=$2; shift 2 ;;
      --yes) yes=1; shift ;;
      *[[:space:],]*) echo "bad argument '$1': one VAR=VALUE per argument, without spaces or commas" >&2; exit 1 ;;
      *=*) vars+=("$1"); shift ;;
      *) echo "unknown option: $1" >&2; exit 1 ;;
    esac
  done
  case $gpus in 1|2|3|4) ;; *) echo "--gpus must be 1..4 (one node)" >&2; exit 1 ;; esac
  # Worst case: the job runs into its time limit. D-HH:MM:SS or HH:MM:SS.
  secs=$(echo "$time" | awk -F'[-:]' '{ if (NF==4) print $1*86400+$2*3600+$3*60+$4; else print $1*3600+$2*60+$3 }')
  worst=$(( secs * gpus * YEN / 3600 ))
  cpus=$(( gpus == 4 ? 144 : gpus * 32 ))
  run=$(date +%Y%m%d-%H%M%S)-$job
  toolchain=$(cat "$ROOT/lean-toolchain")
  commit=$(git -C "$ROOT" rev-parse "$rev^{commit}")
  url=$(git -C "$ROOT" remote get-url origin)
  exports="ALL,FFL_BASE=$BASE_ABS,FFL_BIG=$RIKYU_BIG,FFL_RUN=$run,FFL_TOOLCHAIN=$toolchain,FFL_COMMIT=$commit,FFL_REPO_URL=$url,FFL_YEN_PER_GPU_HOUR=$YEN"
  for v in ${vars[@]+"${vars[@]}"}; do exports+=",$v"; done
  echo "job $PREFIX$job: $gpus GPU ($cpus cores, $((gpus * 400)) GB), limit $time, worst case $worst yen (budget $BUDGET)"
  echo "run $run, commit ${commit:0:12}, toolchain $toolchain ${vars[*]+${vars[*]}}"
  [ "$worst" -le "$BUDGET" ] || { echo "refused: worst-case cost exceeds the budget" >&2; exit 1; }
  if ! git -C "$ROOT" merge-base --is-ancestor "$commit" origin/master 2>/dev/null && ! git -C "$ROOT" branch -r --contains "$commit" | grep -q .; then
    echo "warning: commit $commit is not on any remote branch; the job clones from $url" >&2
  fi
  [ "$yes" = 1 ] || { echo "dry run; add --yes to submit"; exit 0; }
  "$0" push
  remote "mkdir -p $RIKYU_BIG/runs/$run && cd $RIKYU_BASE && sbatch --parsable -A $RIKYU_ACCOUNT -p $PARTITION -N 1 --ntasks=1 --gpus=$gpus --cpus-per-task=$cpus -t $time -J $PREFIX$job --output=$RIKYU_BIG/runs/$run/slurm-%j.out --export=\"$exports\" scripts/$job.sbatch | tee $RIKYU_BIG/runs/$run/jobid"
  echo "submitted; follow it with: rikyu/rikyu.sh status $run"
  ;;
status)
  run=${1:-$(latest_run)}
  remote "squeue -u \$USER -o '%.10i %.9P %.20j %.2t %.10M %.10l %R' | awk 'NR==1 || /$PREFIX/'; python3 $RIKYU_BASE/scripts/status.py $RIKYU_BIG/runs/$run"
  ;;
wait)
  run=${1:-$(latest_run)}
  remote "cd $RIKYU_BIG/runs/$run && while [ ! -f exit_code ] && squeue -h -j \$(cat jobid) 2>/dev/null | grep -q .; do sleep 15; done"
  "$0" status "$run"
  ;;
tail)
  run=${1:-$(latest_run)}
  remote "cd $RIKYU_BIG/runs/$run && p=${2:-\$(cat phase)}; tail -n ${3:-40} \$p.log"
  ;;
fetch)
  run=${1:-$(latest_run)}
  mkdir -p "$ROOT/rikyu/runs/$run"
  # Slurm's own accounting of the job, written next to the logs before copying.
  remote "cd $RIKYU_BIG/runs/$run && sacct -j \$(cat jobid) -P --format=JobID,JobName,State,ExitCode,Start,End,ElapsedRaw,AllocTRES,TotalCPU,UserCPU,SystemCPU,MaxRSS,AveRSS,MaxDiskRead,MaxDiskWrite,AveCPUFreq,ConsumedEnergyRaw,NodeList > sacct.txt 2>&1 || true"
  rsync -a -z -e "$RSH" "$RIKYU_USER@$RIKYU_HOST:${RIKYU_BIG}/runs/$run/" "$ROOT/rikyu/runs/$run/"
  echo "fetched to rikyu/runs/$run"
  ;;
report)
  run=${1:-$(latest_run)}
  "$0" fetch "$run"
  python3 "$ROOT/rikyu/report.py" "$ROOT/rikyu/runs/$run" "$ROOT"
  ;;
publish)
  run=${1:-$(latest_run)}
  "$0" fetch "$run"
  python3 "$ROOT/rikyu/report.py" "$ROOT/rikyu/runs/$run" "$ROOT" --public "$ROOT/docs/index.html"
  touch "$ROOT/docs/.nojekyll"
  ;;
cost)
  since=${1:-$(date +%Y-%m-01)}
  remote "sacct -u \$USER -X -P -n -S $since --format=JobID,JobName%40,State,ElapsedRaw,AllocTRES%80" |
    awk -F'|' -v p="$PREFIX" -v yen="$YEN" 'index($2, p) == 1 {
        g = 0; if (match($5, /gres\/gpu=[0-9]+/)) g = substr($5, RSTART + 9, RLENGTH - 9)
        h = $4 * g / 3600; tot += h
        printf "%-10s %-24s %-12s %7ds %d GPU %8.2f GPU-h %7.0f yen\n", $1, $2, $3, $4, g, h, h * yen }
      END { printf "total since %s: %.2f GPU-h, %.0f yen\n", "'"$since"'", tot, tot * yen }'
  ;;
*)
  sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
  ;;
esac
