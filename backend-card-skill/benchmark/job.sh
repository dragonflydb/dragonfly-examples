#!/usr/bin/env bash
# Runs long benchmarks as detached jobs that survive the agent's shell or session being torn
# down, and records enough state to tell running, completed, failed and killed jobs apart.
# Usage: job.sh start NAME -- COMMAND [ARGS...]
#        job.sh status [NAME]   (every job when NAME is omitted; nonzero unless all are healthy)
#        job.sh wait NAME       (blocks until NAME ends; zero only if it COMPLETED)
#        job.sh stop NAME       (SIGTERM to the job's process group; nonzero if it outlives 150 s)
#        job.sh restart NAME    (reruns NAME's saved command in its saved directory, e.g. after a
#                               reboot killed it; the benchmark drivers resume from their results)
# State lives in $BENCH_JOBS_DIR/NAME (default $BENCH_ROOT/jobs/NAME): cmd, cwd,
# log, started, pid, pidstart; on exit also exit, finished and, after a signal, signal.
# Only one job runs at a time unless JOB_ALLOW_PARALLEL=1: benchmarks share the client CPUs and
# the remote server. JOB_AFTER=NAME queues the new job behind job NAME (status QUEUED), which may
# itself be queued; never wait for another job from inside a job's own script.
# A job ends only after every process in its process group has exited, so the cleanup traps of
# its descendants have finished before a queued job starts.
# Running jobs whose log is silent for STALE_SECONDS (900) are flagged.
set -euo pipefail

JOBS=${BENCH_JOBS_DIR:-${BENCH_ROOT:-$HOME/benchmarks/backend-card}/jobs}
STALE_SECONDS=${STALE_SECONDS:-900}
SELF=$(realpath "$0")

usage() {
  sed -n '4,9p' "$SELF" | sed 's/^# *//' >&2
  exit 1
}

# The start time guards against a recycled PID being mistaken for the job.
alive() { # job dir
  local pid
  pid=$(cat "$1/pid" 2>/dev/null) || return 1
  [ -n "$pid" ] && [ -s "$1/pidstart" ] &&
    [ "$(ps -o lstart= -p "$pid" 2>/dev/null)" = "$(cat "$1/pidstart")" ]
}

# True while a process other than this one remains in this job's process group. The job runs
# as a session and process-group leader, so its PID is the group ID.
group_busy() {
  local p
  for p in $(pgrep -g "$$" || :); do
    [ "$p" != "$$" ] && [ "$(ps -o pgid= -p "$p" 2>/dev/null | tr -d ' ')" = "$$" ] && return 0
  done
  return 1
}

# True if the job in the directory is queued behind job `name`, directly or through a chain of
# queued jobs.
queued_behind() { # job dir, name
  local dir=$1 name=$2 after _
  for _ in $(seq 100); do
    [ -s "$dir/after" ] && alive "$dir" || return 1
    after=$(cat "$dir/after" 2>/dev/null) || return 1
    [ "$after" != "$name" ] || return 0
    dir=$JOBS/$after
  done
  return 1
}

# Waits for job `after` to end, then rechecks that no other job runs except jobs queued behind
# this one. Returns nonzero if the job was signalled while queued or another job is running.
await_turn() { # job dir, name of the job to run after
  local dir=$1 after=$2 other state
  echo "job.sh: queued $(date -Is) behind $after"
  while [ ! -s "$dir/signal" ] && alive "$JOBS/$after"; do
    sleep 5
  done
  [ ! -s "$dir/signal" ] || return 1
  state=$(status_job "$JOBS/$after" || :)
  echo "job.sh: $after ended: ${state%%$'\n'*}"
  if [ "${JOB_ALLOW_PARALLEL:-0}" != 1 ]; then
    for other in "$JOBS"/*/; do
      other=${other%/}
      if [ "$other" != "$dir" ] && alive "$other" &&
        ! queued_behind "$other" "$(basename "$dir")"; then
        echo "job.sh: $(basename "$other") is running; benchmarks must not overlap" >&2
        return 1
      fi
    done
  fi
}

run_job() { # job dir, command...
  local dir=$1 child="" rc=0 waited=0
  shift
  ps -o lstart= -p $$ > "$dir/pidstart"
  echo $$ > "$dir/pid"
  trap 'echo TERM > "$dir/signal"; [ -z "$child" ] || kill -s TERM "$child" 2>/dev/null || :' TERM
  trap 'echo INT > "$dir/signal"; [ -z "$child" ] || kill -s TERM "$child" 2>/dev/null || :' INT
  unset JOB_AFTER

  # If the start that launched this job gave up waiting for the PID above, it marked the job
  # cancelled under the admission lock; taking that lock here settles whether the job may run.
  exec 8>>"${dir%/*}/.admission.lock"
  flock 8
  exec 8>&-
  if [ -e "$dir/cancelled" ]; then
    echo "job.sh: start gave up waiting for this job; not running it"
    rc=1
  elif [ -s "$dir/after" ] && ! await_turn "$dir" "$(cat "$dir/after")"; then
    rc=1
    case $(cat "$dir/signal" 2>/dev/null) in
      TERM) rc=143 ;;
      INT) rc=130 ;;
    esac
  else
    rm -f "$dir/after"
    echo "job.sh: started $(date -Is) in $PWD: $(cat "$dir/cmd")"
    "$@" &
    child=$!

    # A trapped signal interrupts wait; keep waiting until the command itself exits.
    while :; do
      rc=0
      wait "$child" || rc=$?
      kill -0 "$child" 2>/dev/null || break
    done
  fi

  # Descendants may outlive the command, e.g. a grandchild still running its cleanup trap. Keep
  # waiting however long they take: a queued job must not start before they exit.
  while group_busy; do
    if [ "$waited" = 240 ]; then
      echo "job.sh: WARNING: processes of this job are still running after 120 s:"
      pgrep -a -g "$$" | grep -v "^$$ " || :
    fi
    waited=$((waited + 1))

    # `stop` signals the whole group, this sleep included; keep draining after that.
    sleep 0.5 || :
  done
  rm -f "$dir/after"
  echo "$rc" > "$dir/exit"
  date -Is > "$dir/finished"
  echo "job.sh: finished $(date -Is) with exit code $rc"
}

status_job() { # job dir; returns nonzero unless the job is running or completed
  local dir=${1%/} state rc age
  if alive "$dir" && [ -s "$dir/after" ]; then
    state="QUEUED behind $(cat "$dir/after")"
  elif alive "$dir"; then
    state=RUNNING
  elif [ -s "$dir/exit" ]; then
    rc=$(cat "$dir/exit")
    if [ -s "$dir/signal" ]; then
      state="INTERRUPTED by SIG$(cat "$dir/signal"), exit $rc"
    elif [ "$rc" = 0 ]; then
      state=COMPLETED
    else
      state="FAILED, exit $rc"
    fi
  elif [ -s "$dir/pid" ]; then
    state="KILLED: process $(cat "$dir/pid") is gone without an exit record"
  else
    state="NOT STARTED: no pid recorded"
  fi
  age=$(($(date +%s) - $(stat -c %Y "$dir/log")))
  echo "$(basename "$dir"): $state"
  echo "  started $(cat "$dir/started")$([ ! -s "$dir/finished" ] || \
    echo ", finished $(cat "$dir/finished")")"
  echo "  command: $(cut -c1-200 "$dir/cmd")"
  echo "  log: $dir/log (last write ${age}s ago)"
  if [ "$state" = RUNNING ]; then
    [ "$age" -le "$STALE_SECONDS" ] ||
      echo "  WARNING: log silent for more than ${STALE_SECONDS}s; check whether it is stuck"
    echo "  processes:"
    ps -s "$(cat "$dir/pid")" -o pid=,etime=,args= | cut -c1-150 | sed 's/^/    /'
  fi
  echo "  last log lines:"
  tail -n "${STATUS_LINES:-3}" "$dir/log" | cut -c1-150 | sed 's/^/    /'
  [ "$state" = RUNNING ] || [ "$state" = COMPLETED ] || [ "${state%% *}" = QUEUED ]
}

start_job() { # name -- command...
  local name=${1:-} dir other after=${JOB_AFTER:-}
  [ $# -eq 0 ] || shift
  [ "${1:-}" != -- ] || shift
  [[ $name =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]] && [ $# -gt 0 ] || usage
  dir=$JOBS/$name

  # Admission is serialized until the new job publishes its PID, so concurrent starts cannot
  # both pass the checks below and a queued job never sees its predecessor before it is alive.
  mkdir -p "$JOBS"
  exec 8>>"$JOBS/.admission.lock"
  if ! flock -w 60 8; then
    echo "job.sh: another start holds $JOBS/.admission.lock" >&2
    return 1
  fi
  if alive "$dir"; then
    echo "job.sh: $name is already running" >&2
    return 1
  fi
  if [ -n "$after" ] && { [ "$after" = "$name" ] || [ ! -d "$JOBS/$after" ]; }; then
    echo "job.sh: JOB_AFTER=$after is not another job in $JOBS" >&2
    return 1
  fi

  # Restarting a job behind one that is still queued behind its previous run would deadlock.
  if [ -n "$after" ] && queued_behind "$JOBS/$after" "$name"; then
    echo "job.sh: JOB_AFTER=$after is queued behind $name" >&2
    return 1
  fi
  if [ "${JOB_ALLOW_PARALLEL:-0}" != 1 ]; then
    for other in "$JOBS"/*/; do
      other=${other%/}

      # Jobs that `after` waits for, directly or transitively, run before the new job anyway.
      if [ "$(basename "$other")" != "$after" ] && alive "$other" &&
        ! { [ -n "$after" ] && queued_behind "$JOBS/$after" "$(basename "$other")"; }; then
        echo "job.sh: $(basename "$other") is running; benchmarks must not overlap" \
          "(queue with JOB_AFTER=$(basename "$other"))" >&2
        return 1
      fi
    done
  fi
  if [ -e "$dir" ]; then
    mkdir -p "$JOBS/.history"
    mv "$dir" "$JOBS/.history/$name.$(date -u +%Y%m%dT%H%M%SZ)"
  fi
  mkdir -p "$dir"
  [ -z "$after" ] || echo "$after" > "$dir/after"
  printf '%q ' "$@" > "$dir/cmd"
  echo >> "$dir/cmd"
  pwd > "$dir/cwd"
  date -Is > "$dir/started"

  # setsid -f puts the job in a new session immediately orphaned from this shell, so
  # tearing down the caller's process tree, process group or terminal does not reach it. The
  # job must not inherit the admission lock.
  BENCH_JOB=$name setsid -f nohup bash "$SELF" _run "$dir" "$@" > "$dir/log" 2>&1 < /dev/null \
    8>&-
  for _ in $(seq 50); do
    alive "$dir" || [ -s "$dir/exit" ] && break
    sleep 0.1
  done
  if ! alive "$dir" && [ ! -s "$dir/exit" ]; then
    touch "$dir/cancelled"
    echo "job.sh: $name did not start within 5 s and is cancelled; see $dir/log" >&2
    status_job "$dir" || :
    return 1
  fi
  exec 8>&-
  local rc=0
  status_job "$dir" || rc=$?
  echo "job.sh: no completion notice; run \"job.sh wait $name\" in the background now"
  return "$rc"
}

stop_job() { # name
  local dir=$JOBS/${1:?job name required}
  if ! alive "$dir"; then
    echo "job.sh: $1 is not running" >&2
    status_job "$dir" || :
    return 1
  fi
  kill -s TERM -- "-$(cat "$dir/pid")"
  for _ in $(seq 300); do
    alive "$dir" || break
    sleep 0.5
  done
  status_job "$dir" || :
  if alive "$dir"; then
    echo "job.sh: $1 is still running after 150 s; its cleanup has not finished" >&2
    return 1
  fi
}

restart_job() { # name
  local dir=$JOBS/${1:?job name required} cmd
  [ -s "$dir/cmd" ] || { echo "job.sh: no saved command for $1 in $JOBS" >&2; return 1; }
  alive "$dir" && { echo "job.sh: $1 is still running" >&2; return 1; }
  eval "cmd=($(cat "$dir/cmd"))"
  cd "$(cat "$dir/cwd")"
  start_job "$1" -- "${cmd[@]}"
}

wait_job() { # name; returns zero only if the job COMPLETED
  local dir=$JOBS/${1:?job name required}
  [ -d "$dir" ] || { echo "job.sh: no job $1 in $JOBS" >&2; return 1; }
  while alive "$dir"; do
    sleep "${JOB_WAIT_SECONDS:-10}"
  done
  status_job "$dir"
}

main() {
  local dir rc=0
  case ${1:-} in
    start) shift; start_job "$@" ;;
    stop) stop_job "${2:-}" ;;
    restart) restart_job "${2:-}" ;;
    wait) wait_job "${2:-}" ;;
    _run) shift; run_job "$@" ;;
    status)
      if [ -n "${2:-}" ]; then
        [ -d "$JOBS/$2" ] || { echo "job.sh: no job $2 in $JOBS" >&2; return 1; }
        status_job "$JOBS/$2"
        return
      fi
      for dir in "$JOBS"/*/; do
        [ -d "$dir" ] || { echo "job.sh: no jobs in $JOBS"; return 0; }
        status_job "$dir" || rc=1
      done
      return $rc
      ;;
    *) usage ;;
  esac
}

# Bash reads scripts incrementally; keep this on one line so editing the file cannot change
# what a running job executes.
main "$@"; exit
